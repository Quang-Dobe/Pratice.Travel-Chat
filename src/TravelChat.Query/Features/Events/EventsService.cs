using System.Globalization;
using System.Net.Http.Headers;
using System.Text.Json;
using TravelChat.Query.Features.Shared;

namespace TravelChat.Query.Features.Events;

public sealed class EventsService(IHttpClientFactory httpClients, CachedFetch cachedFetch)
{
    public const string SerpApiClient = "events__serpapi";
    public const string TicketmasterClient = "events__ticketmaster";
    public const string PredictHqClient = "events__predicthq";

    private const string SerpApiSource = "serpapi";
    private const string TicketmasterSource = "ticketmaster";
    private const string PredictHqSource = "predicthq";
    private const string TicketmasterUrl = "https://app.ticketmaster.com/discovery/v2/events.json";
    private const string PredictHqUrl = "https://api.predicthq.com/v1/events/";
    private const string IsoDateFormat = "yyyy-MM-dd";
    private const string StartOfDay = "T00:00:00Z";
    private const string EndOfDay = "T23:59:59Z";
    private const string NoKey = "no key set";
    private const string CacheVersion = "v1";
    private const int MaxPerSource = 10;

    private static readonly TimeSpan s_ttl = TimeSpan.FromHours(24);

    private static readonly string[] s_monthDayFormats = ["MMM d yyyy", "MMMM d yyyy"];

    public async Task<ProviderResult<IReadOnlyList<EventItem>>> SearchAsync(
        string city,
        DateOnly start,
        DateOnly end,
        CancellationToken ct)
    {
        var query = string.Join(
            '|',
            CacheVersion,
            CachedFetch.Normalise(city),
            CachedFetch.Normalise(start),
            CachedFetch.Normalise(end));
        var requestedCity = city.Trim();

        var results = await Task.WhenAll(
            cachedFetch.GetWithKeyAsync(
                SerpApiClient,
                query,
                s_ttl,
                (apiKey, token) => FetchSerpApiAsync(requestedCity, start, end, apiKey, token),
                ct),
            cachedFetch.GetWithKeyAsync(
                TicketmasterClient,
                query,
                s_ttl,
                (apiKey, token) => FetchTicketmasterAsync(requestedCity, start, end, apiKey, token),
                ct),
            cachedFetch.GetWithKeyAsync(
                PredictHqClient,
                query,
                s_ttl,
                (apiKey, token) => FetchPredictHqAsync(requestedCity, start, end, apiKey, token),
                ct));

        return Combine(results);
    }

    internal static IReadOnlyList<EventItem> MapSerpApi(string body, DateOnly start, DateOnly end)
    {
        using var document = JsonDocument.Parse(body);
        var root = document.RootElement;
        if (SerpApi.IsNoResults(root))
        {
            return [];
        }

        var results = Child(root, "events_results");
        if (results.ValueKind != JsonValueKind.Array)
        {
            return [];
        }

        var items = new List<EventItem>();
        foreach (var element in results.EnumerateArray())
        {
            var name = element.OptionalString("title")?.Trim();
            var url = SerpApi.HttpsLink(element.OptionalString("link"));
            var date = SerpApiDate(Child(Child(element, "date"), "start_date"), start, end);
            if (string.IsNullOrEmpty(name) || url is null || date is null)
            {
                continue;
            }

            items.Add(new EventItem(name, date, SerpApiPlace(element), url, SerpApiSource));
        }

        return items;
    }

    internal static IReadOnlyList<EventItem> MapTicketmaster(string body)
    {
        using var document = JsonDocument.Parse(body);
        var events = Child(Child(document.RootElement, "_embedded"), "events");
        if (events.ValueKind != JsonValueKind.Array)
        {
            return [];
        }

        var items = new List<EventItem>();
        foreach (var element in events.EnumerateArray())
        {
            var name = element.OptionalString("name")?.Trim();
            var url = SerpApi.HttpsLink(element.OptionalString("url"));
            var starts = Child(Child(element, "dates"), "start");
            var date = IsoDate(starts.OptionalString("localDate")) ?? IsoDate(starts.OptionalString("dateTime"));
            if (string.IsNullOrEmpty(name) || url is null || date is null)
            {
                continue;
            }

            items.Add(new EventItem(name, date, TicketmasterPlace(element), url, TicketmasterSource));
        }

        return items;
    }

    internal static IReadOnlyList<EventItem> MapPredictHq(string body)
    {
        using var document = JsonDocument.Parse(body);
        var results = Child(document.RootElement, "results");
        if (results.ValueKind != JsonValueKind.Array)
        {
            return [];
        }

        var items = new List<EventItem>();
        foreach (var element in results.EnumerateArray())
        {
            var name = element.OptionalString("title")?.Trim();
            var url = SerpApi.HttpsLink(element.OptionalString("url"));
            var date = IsoDate(element.OptionalString("start"));
            if (string.IsNullOrEmpty(name) || url is null || date is null)
            {
                continue;
            }

            items.Add(new EventItem(name, date, PredictHqPlace(element), url, PredictHqSource));
        }

        return items;
    }

    private static ProviderResult<IReadOnlyList<EventItem>> Combine(ProviderResult<IReadOnlyList<EventItem>>[] results)
    {
        var succeeded = results.Where(static result => result.Status == ProviderStatus.Ok).ToList();
        if (succeeded.Count > 0)
        {
            var items = succeeded
                .SelectMany(static result => result.Data ?? [])
                .OrderBy(static item => item.Date, StringComparer.Ordinal)
                .ThenBy(static item => item.Name, StringComparer.Ordinal)
                .ToList();
            return ProviderResult.Ok<IReadOnlyList<EventItem>>(items);
        }

        return results.FirstOrDefault(static result => result.Status != ProviderStatus.Unavailable)
            ?? ProviderResult.Unavailable<IReadOnlyList<EventItem>>(NoKey);
    }

    private static IReadOnlyList<EventItem> Within(IEnumerable<EventItem> items, DateOnly start, DateOnly end)
    {
        var first = CachedFetch.Normalise(start);
        var last = CachedFetch.Normalise(end);
        return
        [
            .. items
                .Where(item => string.CompareOrdinal(item.Date, first) >= 0 && string.CompareOrdinal(item.Date, last) <= 0)
                .OrderBy(static item => item.Date, StringComparer.Ordinal)
                .ThenBy(static item => item.Name, StringComparer.Ordinal)
                .Take(MaxPerSource),
        ];
    }

    private static JsonElement Child(JsonElement parent, string name) =>
        parent.ValueKind == JsonValueKind.Object && parent.TryGetProperty(name, out var child) ? child : default;

    private static JsonElement FirstOf(JsonElement array) =>
        array.ValueKind == JsonValueKind.Array && array.GetArrayLength() > 0 ? array[0] : default;

    private static string? IsoDate(string? value)
    {
        var text = value?.Trim();
        return text is { Length: >= 10 }
            && DateOnly.TryParseExact(text[..10], IsoDateFormat, CultureInfo.InvariantCulture, DateTimeStyles.None, out var date)
                ? CachedFetch.Normalise(date)
                : null;
    }

    private static int[] YearsOf(DateOnly start, DateOnly end) =>
        start.Year == end.Year ? [start.Year] : [start.Year, end.Year];

    private static string? SerpApiDate(JsonElement startDate, DateOnly start, DateOnly end)
    {
        var text = startDate.ValueKind == JsonValueKind.String ? startDate.GetString()?.Trim() : null;
        if (string.IsNullOrEmpty(text))
        {
            return null;
        }

        if (IsoDate(text) is { } iso)
        {
            return iso;
        }

        string? outsideRange = null;
        foreach (var year in YearsOf(start, end))
        {
            var candidate = text + " " + year.ToString(CultureInfo.InvariantCulture);
            if (!DateOnly.TryParseExact(candidate, s_monthDayFormats, CultureInfo.InvariantCulture, DateTimeStyles.None, out var date))
            {
                continue;
            }

            if (date >= start && date <= end)
            {
                return CachedFetch.Normalise(date);
            }

            outsideRange ??= CachedFetch.Normalise(date);
        }

        return outsideRange;
    }

    private static string SerpApiPlace(JsonElement element)
    {
        var address = Child(element, "address");
        var lines = new List<string>();
        if (address.ValueKind == JsonValueKind.Array)
        {
            foreach (var line in address.EnumerateArray())
            {
                if (line.ValueKind == JsonValueKind.String && line.GetString()?.Trim() is { Length: > 0 } text)
                {
                    lines.Add(text);
                }
            }
        }

        return lines.Count > 0
            ? string.Join(", ", lines)
            : Child(element, "venue").OptionalString("name")?.Trim() ?? string.Empty;
    }

    private static string TicketmasterPlace(JsonElement element)
    {
        var venue = FirstOf(Child(Child(element, "_embedded"), "venues"));
        var name = venue.OptionalString("name")?.Trim();
        var city = Child(venue, "city").OptionalString("name")?.Trim();
        return string.Join(", ", new[] { name, city }.Where(static part => !string.IsNullOrEmpty(part)));
    }

    private static string PredictHqPlace(JsonElement element)
    {
        var entities = Child(element, "entities");
        if (entities.ValueKind != JsonValueKind.Array)
        {
            return string.Empty;
        }

        foreach (var entity in entities.EnumerateArray())
        {
            if (entity.OptionalString("type") == "venue" && entity.OptionalString("name")?.Trim() is { Length: > 0 } name)
            {
                return name;
            }
        }

        return string.Empty;
    }

    private async Task<IReadOnlyList<EventItem>> FetchSerpApiAsync(
        string city,
        DateOnly start,
        DateOnly end,
        string apiKey,
        CancellationToken ct)
    {
        var search = Uri.EscapeDataString("Events in " + city);
        var uri = new Uri(
            $"{SerpApi.SearchUrl}?engine=google_events&q={search}&hl=en&api_key={Uri.EscapeDataString(apiKey)}",
            UriKind.Absolute);

        var body = await ResultMapping.GetBodyAsync(httpClients.CreateClient(SerpApiClient), uri, ct);
        return Within(MapSerpApi(body, start, end), start, end);
    }

    private async Task<IReadOnlyList<EventItem>> FetchTicketmasterAsync(
        string city,
        DateOnly start,
        DateOnly end,
        string apiKey,
        CancellationToken ct)
    {
        var startDateTime = Uri.EscapeDataString(CachedFetch.Normalise(start) + StartOfDay);
        var endDateTime = Uri.EscapeDataString(CachedFetch.Normalise(end) + EndOfDay);
        var uri = new Uri(
            $"{TicketmasterUrl}?city={Uri.EscapeDataString(city)}&startDateTime={startDateTime}&endDateTime={endDateTime}"
            + $"&apikey={Uri.EscapeDataString(apiKey)}",
            UriKind.Absolute);

        var body = await ResultMapping.GetBodyAsync(httpClients.CreateClient(TicketmasterClient), uri, ct);
        return Within(MapTicketmaster(body), start, end);
    }

    private async Task<IReadOnlyList<EventItem>> FetchPredictHqAsync(
        string city,
        DateOnly start,
        DateOnly end,
        string apiKey,
        CancellationToken ct)
    {
        var uri = new Uri(
            $"{PredictHqUrl}?q={Uri.EscapeDataString(city)}"
            + $"&active.gte={CachedFetch.Normalise(start)}&active.lte={CachedFetch.Normalise(end)}",
            UriKind.Absolute);

        using var request = new HttpRequestMessage(HttpMethod.Get, uri);
        request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", apiKey);
        using var response = await httpClients.CreateClient(PredictHqClient).SendAsync(request, ct);
        var body = await ResultMapping.ReadSuccessBodyAsync(response, ct);
        return Within(MapPredictHq(body), start, end);
    }
}
