using System.Text.Json;
using Microsoft.EntityFrameworkCore;
using Microsoft.Extensions.Configuration;
using Shouldly;
using TravelChat.User.Data;
using TravelChat.User.Features.Seed;

namespace TravelChat.User.Tests;

[Collection("postgres")]
public sealed class UserSeederTests(PostgresFixture postgres) : IAsyncLifetime, IDisposable
{
    private const string OidOne = "00000000-0000-0000-0000-000000000001";
    private const string OidTwo = "00000000-0000-0000-0000-000000000002";

    private readonly List<string> _files = [];

    public async ValueTask InitializeAsync()
    {
        await using var db = postgres.CreateContext();
        await db.Users.ExecuteDeleteAsync(TestContext.Current.CancellationToken);
    }

    public ValueTask DisposeAsync() => ValueTask.CompletedTask;

    public void Dispose()
    {
        foreach (var file in _files)
        {
            File.Delete(file);
        }
    }

    [Fact]
    public async Task FirstSyncInsertsBothEntriesAsActive()
    {
        await SyncAsync(Json((OidOne, "One", "one@example.invalid"), (OidTwo, "Two", "two@example.invalid")));

        var rows = await ReadUsersAsync();
        rows.Count.ShouldBe(2);
        rows.ShouldAllBe(u => u.IsActive);
        rows.Select(u => u.Oid).ShouldBe([OidOne, OidTwo], ignoreOrder: true);
    }

    [Fact]
    public async Task SecondSyncWithEntryRemovedDeactivatesItAndKeepsIds()
    {
        await SyncAsync(Json((OidOne, "One", "one@example.invalid"), (OidTwo, "Two", "two@example.invalid")));
        var before = (await ReadUsersAsync()).ToDictionary(u => u.Oid, u => u.Id);

        await SyncAsync(Json((OidOne, "One", "one@example.invalid")));

        var after = await ReadUsersAsync();
        after.Count.ShouldBe(2);
        after.Single(u => u.Oid == OidOne).IsActive.ShouldBeTrue();
        after.Single(u => u.Oid == OidTwo).IsActive.ShouldBeFalse();
        after.ShouldAllBe(u => u.Id == before[u.Oid]);
    }

    [Fact]
    public async Task ReAddedEntryReactivatesTheSameId()
    {
        await SyncAsync(Json((OidOne, "One", "one@example.invalid"), (OidTwo, "Two", "two@example.invalid")));
        var originalId = (await ReadUsersAsync()).Single(u => u.Oid == OidTwo).Id;
        await SyncAsync(Json((OidOne, "One", "one@example.invalid")));

        await SyncAsync(Json((OidOne, "One", "one@example.invalid"), (OidTwo, "Two", "two@example.invalid")));

        var row = (await ReadUsersAsync()).Single(u => u.Oid == OidTwo);
        row.IsActive.ShouldBeTrue();
        row.Id.ShouldBe(originalId);
    }

    [Fact]
    public async Task ChangedNameAndEmailUpdateInPlace()
    {
        await SyncAsync(Json((OidOne, "One", "one@example.invalid")));
        var originalId = (await ReadUsersAsync()).Single().Id;

        await SyncAsync(Json((OidOne, "Renamed", "renamed@example.invalid")));

        var row = (await ReadUsersAsync()).Single();
        row.Id.ShouldBe(originalId);
        row.Name.ShouldBe("Renamed");
        row.Email.ShouldBe("renamed@example.invalid");
    }

    [Fact]
    public async Task ResyncWithTheUserStillListedKeepsItsProfileRow()
    {
        await SyncAsync(Json((OidOne, "One", "one@example.invalid")));
        var userId = (await ReadUsersAsync()).Single().Id;
        var updatedAt = new DateTimeOffset(2026, 11, 24, 8, 0, 0, TimeSpan.Zero);
        await AddProfileAsync(userId, updatedAt);

        await SyncAsync(Json((OidOne, "Renamed", "renamed@example.invalid")));

        await AssertProfileUnchangedAsync(userId, updatedAt);
    }

    [Fact]
    public async Task ResyncWithTheUserRemovedKeepsItsProfileRow()
    {
        await SyncAsync(Json((OidOne, "One", "one@example.invalid"), (OidTwo, "Two", "two@example.invalid")));
        var userId = (await ReadUsersAsync()).Single(u => u.Oid == OidTwo).Id;
        var updatedAt = new DateTimeOffset(2026, 11, 24, 8, 0, 0, TimeSpan.Zero);
        await AddProfileAsync(userId, updatedAt);

        await SyncAsync(Json((OidOne, "One", "one@example.invalid")));

        (await ReadUsersAsync()).Single(u => u.Oid == OidTwo).IsActive.ShouldBeFalse();
        await AssertProfileUnchangedAsync(userId, updatedAt);
    }

    [Theory]
    [InlineData("not json")]
    [InlineData("{}")]
    public async Task MalformedFileThrowsJsonException(string content)
    {
        var path = WriteFile(content);

        await Assert.ThrowsAsync<JsonException>(() => SyncFileAsync(path));
    }

    [Theory]
    [InlineData("""[{"name":"A","email":"a@x"}]""")]
    [InlineData("""[{"oid":"a","name":"A"}]""")]
    [InlineData("""[{"oid":"a","name":"A","email":""}]""")]
    [InlineData("""[{"oid":"a","name":"A","email":"a@x"},{"oid":"a","name":"B","email":"b@x"}]""")]
    public async Task InvalidEntriesThrowInvalidOperationException(string content)
    {
        var path = WriteFile(content);

        await Assert.ThrowsAsync<InvalidOperationException>(() => SyncFileAsync(path));
    }

    private static string Json(params (string Oid, string Name, string Email)[] entries) =>
        "[" + string.Join(",", entries.Select(e => $$"""{"oid":"{{e.Oid}}","name":"{{e.Name}}","email":"{{e.Email}}"}""")) + "]";

    private string WriteFile(string content)
    {
        var path = Path.Combine(Path.GetTempPath(), Path.GetRandomFileName() + ".json");
        File.WriteAllText(path, content);
        _files.Add(path);
        return path;
    }

    private Task SyncAsync(string json) => SyncFileAsync(WriteFile(json));

    private async Task SyncFileAsync(string path)
    {
        await using var db = postgres.CreateContext();
        var configuration = new ConfigurationBuilder()
            .AddInMemoryCollection(new Dictionary<string, string?> { ["Seed:UsersFile"] = path })
            .Build();
        await new UserSeeder(db, configuration).SyncAsync(TestContext.Current.CancellationToken);
    }

    private async Task<List<AppUser>> ReadUsersAsync()
    {
        await using var db = postgres.CreateContext();
        return await db.Users.AsNoTracking().ToListAsync(TestContext.Current.CancellationToken);
    }

    private async Task AddProfileAsync(Guid userId, DateTimeOffset updatedAt)
    {
        await using var db = postgres.CreateContext();
        db.Profiles.Add(new UserProfile
        {
            UserId = userId,
            Nationality = "Vietnamese",
            SecondPassport = "French",
            HomeCity = "Hanoi",
            Language = "vi",
            UpdatedAt = updatedAt,
        });
        await db.SaveChangesAsync(TestContext.Current.CancellationToken);
    }

    private async Task AssertProfileUnchangedAsync(Guid userId, DateTimeOffset updatedAt)
    {
        await using var db = postgres.CreateContext();
        var profile = (await db.Profiles.AsNoTracking().ToListAsync(TestContext.Current.CancellationToken)).Single();
        profile.UserId.ShouldBe(userId);
        profile.Nationality.ShouldBe("Vietnamese");
        profile.SecondPassport.ShouldBe("French");
        profile.HomeCity.ShouldBe("Hanoi");
        profile.Language.ShouldBe("vi");
        profile.UpdatedAt.ShouldBe(updatedAt);
    }
}
