using System.Net;
using System.Net.Http.Headers;
using System.Net.Http.Json;
using System.Security.Cryptography;
using System.Text.Json;
using Microsoft.EntityFrameworkCore;
using Microsoft.IdentityModel.JsonWebTokens;
using Microsoft.IdentityModel.Tokens;
using Shouldly;
using TravelChat.User.Data;
using TravelChat.User.Features.Me;

namespace TravelChat.User.Tests;

[Collection("postgres")]
public sealed class ProfileEndpointTests(PostgresFixture postgres) : IAsyncLifetime
{
    private const string KeyId = "test-key";
    private const string Issuer = "q-gateway";
    private const string Audience = "q-internal";
    private const string OidA = "11111111-1111-1111-1111-111111111111";
    private const string OidB = "22222222-2222-2222-2222-222222222222";
    private const string MePath = "/users/me";
    private const string OldProfilePath = "/users/me/profile";

    private static readonly ProfileRequest s_full = new("Vietnamese", "French", "Hanoi", "vi");
    private static readonly ProfileResponse s_fullResponse = new("Vietnamese", "French", "Hanoi", "vi");
    private static readonly ProfileResponse s_empty = new(null, null, null, null);

    private readonly RSA _rsa = RSA.Create(2048);
    private string _usersFile = string.Empty;
    private UserApiFactory _factory = null!;

    public async ValueTask InitializeAsync()
    {
        await using var db = postgres.CreateContext();
        await db.Profiles.ExecuteDeleteAsync(TestContext.Current.CancellationToken);
        await db.Users.ExecuteDeleteAsync(TestContext.Current.CancellationToken);

        _usersFile = Path.Combine(Path.GetTempPath(), Path.GetRandomFileName() + ".json");
        await File.WriteAllTextAsync(_usersFile, "[]", TestContext.Current.CancellationToken);
        _factory = new UserApiFactory(
            postgres.ConnectionString,
            _usersFile,
            new RsaSecurityKey(_rsa) { KeyId = KeyId });
        _ = _factory.Services;
    }

    public async ValueTask DisposeAsync()
    {
        await _factory.DisposeAsync();
        _rsa.Dispose();
        File.Delete(_usersFile);
    }

    [Fact]
    public async Task SavedProfileIsReturnedByGet()
    {
        await AddUserAsync(OidA);
        var before = DateTimeOffset.UtcNow.AddMinutes(-1);

        var saved = await PutProfileAsync(Token(OidA), s_full);

        saved.StatusCode.ShouldBe(HttpStatusCode.OK);
        var savedBody = await saved.Content.ReadFromJsonAsync<MeResponse>(TestContext.Current.CancellationToken);
        savedBody.ShouldNotBeNull();
        savedBody.Profile.ShouldBe(s_fullResponse);
        (await ReadProfileAsync(OidA)).ShouldBe(s_fullResponse);
        var row = (await ReadRowsAsync()).Single();
        row.UpdatedAt.ShouldBeGreaterThan(before);
    }

    [Fact]
    public async Task SaveReturnsIdNameAndEmailWithTheSavedProfile()
    {
        var id = await AddUserAsync(OidA);

        var response = await PutProfileAsync(Token(OidA), s_full);

        response.StatusCode.ShouldBe(HttpStatusCode.OK);
        var body = await response.Content.ReadFromJsonAsync<MeResponse>(TestContext.Current.CancellationToken);
        body.ShouldNotBeNull();
        body.Id.ShouldBe(id);
        body.Name.ShouldBe("Profile User");
        body.Email.ShouldBe("profile@example.invalid");
        body.Profile.ShouldBe(s_fullResponse);
    }

    [Fact]
    public async Task OldProfilePathIsGone()
    {
        await AddUserAsync(OidA);
        using var client = CreateClient(Token(OidA));

        var get = await client.GetAsync(OldProfilePath, TestContext.Current.CancellationToken);
        var put = await client.PutAsJsonAsync(OldProfilePath, s_full, TestContext.Current.CancellationToken);

        get.StatusCode.ShouldBe(HttpStatusCode.NotFound);
        put.StatusCode.ShouldBe(HttpStatusCode.NotFound);
        (await ReadRowsAsync()).ShouldBeEmpty();
    }

    [Fact]
    public async Task SecondSaveUpdatesTheSameRow()
    {
        await AddUserAsync(OidA);
        await SaveProfileAsync(OidA, s_full);
        var first = (await ReadRowsAsync()).Single();
        var replacement = new ProfileRequest("German", null, "Berlin", "de");

        await SaveProfileAsync(OidA, replacement);

        (await ReadProfileAsync(OidA)).ShouldBe(new ProfileResponse("German", null, "Berlin", "de"));
        var second = (await ReadRowsAsync()).Single();
        second.UserId.ShouldBe(first.UserId);
        second.UpdatedAt.ShouldBeGreaterThanOrEqualTo(first.UpdatedAt);
    }

    [Fact]
    public async Task UserWithNoRowGetsAllNulls()
    {
        await AddUserAsync(OidA);

        var response = await GetProfileAsync(Token(OidA));

        response.StatusCode.ShouldBe(HttpStatusCode.OK);
        var body = await response.Content.ReadFromJsonAsync<MeResponse>(TestContext.Current.CancellationToken);
        body.ShouldNotBeNull();
        body.Profile.ShouldBe(s_empty);
        (await ReadRowsAsync()).ShouldBeEmpty();
    }

    [Fact]
    public async Task ValuesAreTrimmedBeforeTheyAreStored()
    {
        await AddUserAsync(OidA);

        await SaveProfileAsync(OidA, new ProfileRequest("  Vietnamese ", null, " Hanoi", "vi  "));

        (await ReadProfileAsync(OidA)).ShouldBe(new ProfileResponse("Vietnamese", null, "Hanoi", "vi"));
    }

    [Fact]
    public async Task ClearingOneFieldStoresNull()
    {
        await AddUserAsync(OidA);
        await SaveProfileAsync(OidA, s_full);

        await SaveProfileAsync(OidA, s_full with { SecondPassport = string.Empty });

        (await ReadProfileAsync(OidA)).ShouldBe(s_fullResponse with { SecondPassport = null });
        var row = (await ReadRowsAsync()).Single();
        row.SecondPassport.ShouldBeNull();
        row.Nationality.ShouldBe("Vietnamese");
    }

    [Fact]
    public async Task AllFourEmptyDeletesTheRow()
    {
        await AddUserAsync(OidA);
        await SaveProfileAsync(OidA, s_full);
        (await ReadRowsAsync()).Count.ShouldBe(1);

        var response = await PutProfileAsync(Token(OidA), new ProfileRequest(null, string.Empty, "   ", string.Empty));

        response.StatusCode.ShouldBe(HttpStatusCode.OK);
        var body = await response.Content.ReadFromJsonAsync<MeResponse>(TestContext.Current.CancellationToken);
        body.ShouldNotBeNull();
        body.Profile.ShouldBe(s_empty);
        (await ReadRowsAsync()).Count.ShouldBe(0);
        (await ReadProfileAsync(OidA)).ShouldBe(s_empty);
    }

    [Fact]
    public async Task AllFourEmptyWithoutARowStillReturns200()
    {
        await AddUserAsync(OidA);

        var response = await PutProfileAsync(Token(OidA), new ProfileRequest(null, null, null, null));

        response.StatusCode.ShouldBe(HttpStatusCode.OK);
        (await ReadRowsAsync()).ShouldBeEmpty();
    }

    [Theory]
    [InlineData("nationality")]
    [InlineData("secondPassport")]
    [InlineData("homeCity")]
    [InlineData("language")]
    public async Task FieldLongerThan100Returns422AndStoresNothing(string field)
    {
        await AddUserAsync(OidA);

        var response = await PutProfileAsync(Token(OidA), WithField(s_full, field, new string('x', 101)));

        response.StatusCode.ShouldBe(HttpStatusCode.UnprocessableEntity);
        using var problem = JsonDocument.Parse(
            await response.Content.ReadAsStringAsync(TestContext.Current.CancellationToken));
        problem.RootElement.GetProperty("errors").TryGetProperty(field, out _).ShouldBeTrue();
        (await ReadRowsAsync()).ShouldBeEmpty();
    }

    [Fact]
    public async Task InvalidSaveLeavesTheExistingRowUnchanged()
    {
        await AddUserAsync(OidA);
        await SaveProfileAsync(OidA, s_full);

        var response = await PutProfileAsync(Token(OidA), s_full with { HomeCity = new string('x', 101) });

        response.StatusCode.ShouldBe(HttpStatusCode.UnprocessableEntity);
        (await ReadProfileAsync(OidA)).ShouldBe(s_fullResponse);
    }

    [Fact]
    public async Task ExactlyOneHundredCharactersIsAccepted()
    {
        await AddUserAsync(OidA);
        var city = new string('h', 100);

        await SaveProfileAsync(OidA, s_full with { HomeCity = city });

        (await ReadProfileAsync(OidA)).HomeCity.ShouldBe(city);
    }

    [Fact]
    public async Task OtherUserGetNeverReadsAnothersProfile()
    {
        await AddUserAsync(OidA);
        await AddUserAsync(OidB);
        await SaveProfileAsync(OidA, s_full);

        (await ReadProfileAsync(OidB)).ShouldBe(s_empty);
    }

    [Fact]
    public async Task OtherUserSaveNeverChangesAnothersProfile()
    {
        await AddUserAsync(OidA);
        await AddUserAsync(OidB);
        await SaveProfileAsync(OidA, s_full);

        await SaveProfileAsync(OidB, new ProfileRequest("German", null, "Berlin", "de"));

        (await ReadProfileAsync(OidA)).ShouldBe(s_fullResponse);
        (await ReadProfileAsync(OidB)).ShouldBe(new ProfileResponse("German", null, "Berlin", "de"));
        (await ReadRowsAsync()).Count.ShouldBe(2);
    }

    [Fact]
    public async Task OtherUserClearNeverDeletesAnothersProfile()
    {
        await AddUserAsync(OidA);
        await AddUserAsync(OidB);
        await SaveProfileAsync(OidA, s_full);

        await SaveProfileAsync(OidB, new ProfileRequest(null, null, null, null));

        (await ReadProfileAsync(OidA)).ShouldBe(s_fullResponse);
        (await ReadRowsAsync()).Count.ShouldBe(1);
    }

    [Fact]
    public async Task InactiveUserReturns404AndItsRowIsKept()
    {
        var id = await AddUserAsync(OidA, isActive: false);
        await AddRowAsync(id, s_fullResponse);

        var get = await GetProfileAsync(Token(OidA));
        var put = await PutProfileAsync(Token(OidA), new ProfileRequest("German", null, null, null));

        get.StatusCode.ShouldBe(HttpStatusCode.NotFound);
        put.StatusCode.ShouldBe(HttpStatusCode.NotFound);
        var row = (await ReadRowsAsync()).Single();
        row.Nationality.ShouldBe("Vietnamese");
        row.HomeCity.ShouldBe("Hanoi");
    }

    [Fact]
    public async Task UnknownUserReturns404AndStoresNothing()
    {
        var get = await GetProfileAsync(Token(OidA));
        var put = await PutProfileAsync(Token(OidA), s_full);

        get.StatusCode.ShouldBe(HttpStatusCode.NotFound);
        put.StatusCode.ShouldBe(HttpStatusCode.NotFound);
        (await ReadRowsAsync()).ShouldBeEmpty();
    }

    [Fact]
    public async Task NoTokenReturns401()
    {
        await AddUserAsync(OidA);

        var get = await GetProfileAsync(token: null);
        var put = await PutProfileAsync(token: null, s_full);

        get.StatusCode.ShouldBe(HttpStatusCode.Unauthorized);
        put.StatusCode.ShouldBe(HttpStatusCode.Unauthorized);
        (await ReadRowsAsync()).ShouldBeEmpty();
    }

    [Fact]
    public async Task TokenWithoutSubReturns401()
    {
        await AddUserAsync(OidA);

        var get = await GetProfileAsync(Token(sub: null));
        var put = await PutProfileAsync(Token(sub: null), s_full);

        get.StatusCode.ShouldBe(HttpStatusCode.Unauthorized);
        put.StatusCode.ShouldBe(HttpStatusCode.Unauthorized);
        (await ReadRowsAsync()).ShouldBeEmpty();
    }

    [Fact]
    public async Task DeletingTheUserDeletesItsProfileRow()
    {
        await AddUserAsync(OidA);
        await SaveProfileAsync(OidA, s_full);
        (await ReadRowsAsync()).Count.ShouldBe(1);

        await using var db = postgres.CreateContext();
        await db.Users.ExecuteDeleteAsync(TestContext.Current.CancellationToken);

        (await ReadRowsAsync()).ShouldBeEmpty();
    }

    private static ProfileRequest WithField(ProfileRequest request, string field, string value) => field switch
    {
        "nationality" => request with { Nationality = value },
        "secondPassport" => request with { SecondPassport = value },
        "homeCity" => request with { HomeCity = value },
        "language" => request with { Language = value },
        _ => throw new ArgumentOutOfRangeException(nameof(field)),
    };

    private async Task<Guid> AddUserAsync(string oid, bool isActive = true)
    {
        await using var db = postgres.CreateContext();
        var user = new AppUser
        {
            Id = Guid.NewGuid(),
            Oid = oid,
            Name = "Profile User",
            Email = "profile@example.invalid",
            IsActive = isActive,
        };
        db.Users.Add(user);
        await db.SaveChangesAsync(TestContext.Current.CancellationToken);
        return user.Id;
    }

    private async Task AddRowAsync(Guid userId, ProfileResponse values)
    {
        await using var db = postgres.CreateContext();
        db.Profiles.Add(new UserProfile
        {
            UserId = userId,
            Nationality = values.Nationality,
            SecondPassport = values.SecondPassport,
            HomeCity = values.HomeCity,
            Language = values.Language,
            UpdatedAt = DateTimeOffset.UtcNow,
        });
        await db.SaveChangesAsync(TestContext.Current.CancellationToken);
    }

    private async Task<List<UserProfile>> ReadRowsAsync()
    {
        await using var db = postgres.CreateContext();
        return await db.Profiles.AsNoTracking().ToListAsync(TestContext.Current.CancellationToken);
    }

    private async Task SaveProfileAsync(string oid, ProfileRequest request)
    {
        var response = await PutProfileAsync(Token(oid), request);
        response.StatusCode.ShouldBe(HttpStatusCode.OK);
    }

    private async Task<ProfileResponse> ReadProfileAsync(string oid)
    {
        var response = await GetProfileAsync(Token(oid));
        response.StatusCode.ShouldBe(HttpStatusCode.OK);
        var body = await response.Content.ReadFromJsonAsync<MeResponse>(TestContext.Current.CancellationToken);
        body.ShouldNotBeNull();
        return body.Profile;
    }

    private async Task<HttpResponseMessage> GetProfileAsync(string? token)
    {
        using var client = CreateClient(token);
        return await client.GetAsync(MePath, TestContext.Current.CancellationToken);
    }

    private async Task<HttpResponseMessage> PutProfileAsync(string? token, ProfileRequest body)
    {
        using var client = CreateClient(token);
        return await client.PutAsJsonAsync(MePath, body, TestContext.Current.CancellationToken);
    }

    private HttpClient CreateClient(string? token)
    {
        var client = _factory.CreateClient();
        if (token is not null)
        {
            client.DefaultRequestHeaders.Authorization = new AuthenticationHeaderValue("Bearer", token);
        }

        return client;
    }

    private string Token(string? sub)
    {
        var now = DateTime.UtcNow;
        var claims = new Dictionary<string, object>();
        if (sub is not null)
        {
            claims["sub"] = sub;
        }

        var descriptor = new SecurityTokenDescriptor
        {
            Issuer = Issuer,
            Audience = Audience,
            NotBefore = now.AddMinutes(-1),
            Expires = now.AddMinutes(10),
            SigningCredentials = new SigningCredentials(
                new RsaSecurityKey(_rsa) { KeyId = KeyId },
                SecurityAlgorithms.RsaSha256),
            Claims = claims,
        };

        return new JsonWebTokenHandler().CreateToken(descriptor);
    }
}
