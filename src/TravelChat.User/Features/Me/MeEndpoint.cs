using System.Globalization;
using System.Security.Claims;
using Microsoft.AspNetCore.Http.HttpResults;
using Microsoft.EntityFrameworkCore;
using TravelChat.User.Data;

namespace TravelChat.User.Features.Me;

public sealed record ProfileResponse(string? Nationality, string? SecondPassport, string? HomeCity, string? Language);

public sealed record ProfileRequest(string? Nationality, string? SecondPassport, string? HomeCity, string? Language);

public sealed record MeResponse(Guid Id, string Name, string Email, ProfileResponse Profile);

public static class MeEndpoint
{
    private const string RoutePath = "/users/me";

    private static readonly ProfileResponse s_empty = new(null, null, null, null);

    public static IEndpointRouteBuilder MapMe(this IEndpointRouteBuilder app)
    {
        app.MapGet(RoutePath, GetAsync);
        app.MapPut(RoutePath, SaveAsync);
        return app;
    }

    private static async Task<Results<Ok<MeResponse>, ProblemHttpResult, UnauthorizedHttpResult>> GetAsync(
        ClaimsPrincipal principal,
        UserDbContext db,
        CancellationToken ct)
    {
        var sub = principal.FindFirst("sub")?.Value;
        if (string.IsNullOrWhiteSpace(sub))
        {
            return TypedResults.Unauthorized();
        }

        var me = await db.Users
            .AsNoTracking()
            .Where(u => u.Oid == sub && u.IsActive)
            .Select(u => new
            {
                u.Id,
                u.Name,
                u.Email,
                Profile = db.Profiles
                    .Where(p => p.UserId == u.Id)
                    .Select(p => new ProfileResponse(p.Nationality, p.SecondPassport, p.HomeCity, p.Language))
                    .FirstOrDefault(),
            })
            .FirstOrDefaultAsync(ct);

        return me is null
            ? UserNotFound()
            : TypedResults.Ok(new MeResponse(me.Id, me.Name, me.Email, me.Profile ?? s_empty));
    }

    private static async Task<Results<Ok<MeResponse>, ProblemHttpResult, UnauthorizedHttpResult>> SaveAsync(
        ProfileRequest request,
        ClaimsPrincipal principal,
        UserDbContext db,
        CancellationToken ct)
    {
        var sub = principal.FindFirst("sub")?.Value;
        if (string.IsNullOrWhiteSpace(sub))
        {
            return TypedResults.Unauthorized();
        }

        var user = await db.Users
            .AsNoTracking()
            .Where(u => u.Oid == sub && u.IsActive)
            .Select(u => new { u.Id, u.Name, u.Email })
            .FirstOrDefaultAsync(ct);
        if (user is null)
        {
            return UserNotFound();
        }

        var cleaned = new ProfileResponse(
            Clean(request.Nationality),
            Clean(request.SecondPassport),
            Clean(request.HomeCity),
            Clean(request.Language));

        var errors = new Dictionary<string, string[]>();
        CheckLength(errors, "nationality", cleaned.Nationality);
        CheckLength(errors, "secondPassport", cleaned.SecondPassport);
        CheckLength(errors, "homeCity", cleaned.HomeCity);
        CheckLength(errors, "language", cleaned.Language);
        if (errors.Count > 0)
        {
            return TypedResults.Problem(
                statusCode: StatusCodes.Status422UnprocessableEntity,
                title: "Profile is invalid",
                extensions: new Dictionary<string, object?> { ["errors"] = errors });
        }

        if (cleaned == s_empty)
        {
            await db.Profiles.Where(p => p.UserId == user.Id).ExecuteDeleteAsync(ct);
        }
        else
        {
            var row = await db.Profiles.FirstOrDefaultAsync(p => p.UserId == user.Id, ct);
            if (row is null)
            {
                row = new UserProfile { UserId = user.Id };
                db.Profiles.Add(row);
            }

            row.Nationality = cleaned.Nationality;
            row.SecondPassport = cleaned.SecondPassport;
            row.HomeCity = cleaned.HomeCity;
            row.Language = cleaned.Language;
            row.UpdatedAt = DateTimeOffset.UtcNow;
            await db.SaveChangesAsync(ct);
        }

        return TypedResults.Ok(new MeResponse(user.Id, user.Name, user.Email, cleaned));
    }

    private static ProblemHttpResult UserNotFound() =>
        TypedResults.Problem(statusCode: StatusCodes.Status404NotFound, title: "User not found");

    private static string? Clean(string? value)
    {
        var text = value?.Trim();
        return string.IsNullOrEmpty(text) ? null : text;
    }

    private static void CheckLength(Dictionary<string, string[]> errors, string field, string? value)
    {
        if (value is { Length: > UserProfile.MaxLength })
        {
            errors[field] =
            [
                $"{field} must be at most {UserProfile.MaxLength.ToString(CultureInfo.InvariantCulture)} characters.",
            ];
        }
    }
}
