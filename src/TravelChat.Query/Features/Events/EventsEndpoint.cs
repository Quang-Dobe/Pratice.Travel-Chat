using Microsoft.AspNetCore.Http.HttpResults;
using TravelChat.Query.Features.Shared;

namespace TravelChat.Query.Features.Events;

public static class EventsEndpoint
{
    private const int MaxCityLength = 100;

    public static IEndpointRouteBuilder MapEvents(this IEndpointRouteBuilder app)
    {
        app.MapGet("/events/search", HandleAsync);
        return app;
    }

    private static async Task<Results<Ok<ProviderResult<IReadOnlyList<EventItem>>>, ValidationProblem>> HandleAsync(
        string? city,
        string? start,
        string? end,
        EventsService events,
        CancellationToken ct)
    {
        var errors = new QueryErrors();
        var cityText = errors.RequireText(city, "city", MaxCityLength);
        var startDate = errors.RequireDate(start, "start");
        var endDate = errors.RequireDate(end, "end");

        if (startDate is { } first && endDate is { } last && last < first)
        {
            errors.Add("end", "end must not be before start.");
        }

        if (errors.Any || cityText is null || startDate is null || endDate is null)
        {
            return TypedResults.ValidationProblem(errors.Errors);
        }

        var result = await events.SearchAsync(cityText, startDate.Value, endDate.Value, ct);
        return TypedResults.Ok(result);
    }
}
