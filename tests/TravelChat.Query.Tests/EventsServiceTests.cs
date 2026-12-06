using System.Globalization;
using System.Net;
using Shouldly;
using TravelChat.Query.Features.Events;
using TravelChat.Query.Features.Shared;

namespace TravelChat.Query.Tests;

public sealed class EventsServiceTests
{
    private const string SerpApiHost = "serpapi.com";
    private const string TicketmasterHost = "app.ticketmaster.com";
    private const string PredictHqHost = "api.predicthq.com";

    private const string SerpApiBody = """
        {
          "events_results": [
            { "title": "Tokyo Jazz Night", "date": { "start_date": "Dec 2", "when": "Wed, Dec 2, 7 PM" },
              "address": ["Blue Note Tokyo", "Minato City, Tokyo"], "link": "https://serp.example/jazz" },
            { "title": "Insecure Show", "date": { "start_date": "Dec 2" }, "link": "http://insecure.example/show" },
            { "date": { "start_date": "Dec 2" }, "link": "https://nameless.example/show" },
            { "title": "Undated", "link": "https://undated.example/show" }
          ]
        }
        """;

    private const string TicketmasterBody = """
        {
          "_embedded": {
            "events": [
              { "name": "Tokyo Jazz Night", "url": "https://tm.example/jazz",
                "dates": { "start": { "localDate": "2026-12-02" } },
                "_embedded": { "venues": [ { "name": "Blue Note Tokyo", "city": { "name": "Tokyo" } } ] } },
              { "name": "Insecure Show", "url": "http://insecure.example/show",
                "dates": { "start": { "localDate": "2026-12-02" } } },
              { "url": "https://nameless.example/show", "dates": { "start": { "localDate": "2026-12-02" } } },
              { "name": "Undated", "url": "https://undated.example/show" }
            ]
          },
          "page": { "size": 20 }
        }
        """;

    private const string PredictHqBody = """
        {
          "count": 4,
          "results": [
            { "title": "Tokyo Jazz Night", "start": "2026-12-02T10:00:00Z", "url": "https://phq.example/jazz",
              "entities": [ { "type": "person", "name": "Someone" }, { "type": "venue", "name": "Blue Note Tokyo" } ] },
            { "title": "Insecure Show", "start": "2026-12-02T10:00:00Z", "url": "http://insecure.example/show" },
            { "start": "2026-12-02T10:00:00Z", "url": "https://nameless.example/show" },
            { "title": "Undated", "url": "https://undated.example/show" }
          ]
        }
        """;

    private const string EmptySerpApi = """{"events_results":[]}""";
    private const string EmptyTicketmaster = """{"page":{"size":20}}""";
    private const string EmptyPredictHq = """{"results":[]}""";

    private static readonly Dictionary<string, string?> s_allKeys = new()
    {
        ["ProviderKeys:events:serpapi"] = "serp-secret",
        ["ProviderKeys:events:ticketmaster"] = "tm-secret",
        ["ProviderKeys:events:predicthq"] = "phq-secret",
    };

    private static readonly DateOnly s_start = new(2026, 12, 1);
    private static readonly DateOnly s_end = new(2026, 12, 4);

    [Fact]
    public void SerpApiMapperReadsNameDatePlaceUrlAndSource()
    {
        var items = EventsService.MapSerpApi(SerpApiBody, s_start, s_end);

        items.ShouldHaveSingleItem().ShouldBe(new EventItem(
            "Tokyo Jazz Night",
            "2026-12-02",
            "Blue Note Tokyo, Minato City, Tokyo",
            "https://serp.example/jazz",
            "serpapi"));
    }

    [Fact]
    public void SerpApiMapperPutsAYearlessDateInTheYearThatFitsTheRange()
    {
        const string body = """
            {
              "events_results": [
                { "title": "Countdown", "date": { "start_date": "Dec 31" }, "link": "https://serp.example/dec" },
                { "title": "First Shrine Visit", "date": { "start_date": "Jan 2" }, "link": "https://serp.example/jan" }
              ]
            }
            """;

        var items = EventsService.MapSerpApi(body, new DateOnly(2026, 12, 30), new DateOnly(2027, 1, 3));

        string.Join(' ', items.Select(item => item.Date)).ShouldBe("2026-12-31 2027-01-02");
    }

    [Fact]
    public void TicketmasterMapperReadsNameDatePlaceUrlAndSource()
    {
        var items = EventsService.MapTicketmaster(TicketmasterBody);

        items.ShouldHaveSingleItem().ShouldBe(new EventItem(
            "Tokyo Jazz Night",
            "2026-12-02",
            "Blue Note Tokyo, Tokyo",
            "https://tm.example/jazz",
            "ticketmaster"));
    }

    [Fact]
    public void PredictHqMapperReadsNameDatePlaceUrlAndSource()
    {
        var items = EventsService.MapPredictHq(PredictHqBody);

        items.ShouldHaveSingleItem().ShouldBe(new EventItem(
            "Tokyo Jazz Night",
            "2026-12-02",
            "Blue Note Tokyo",
            "https://phq.example/jazz",
            "predicthq"));
    }

    [Fact]
    public void MappersAnswerEmptyWhenTheProviderHasNoEventList()
    {
        EventsService.MapTicketmaster(EmptyTicketmaster).ShouldBeEmpty();
        EventsService.MapPredictHq("{}").ShouldBeEmpty();
        EventsService.MapSerpApi("{}", s_start, s_end).ShouldBeEmpty();
    }

    [Fact]
    public async Task EveryMappedItemHasAnHttpsUrl()
    {
        var ct = TestContext.Current.CancellationToken;
        using var rig = new CacheRig(s_allKeys);
        var service = new EventsService(new StubHttpClientFactory(AllSources()), rig.Fetch);

        var result = await service.SearchAsync("Tokyo", s_start, s_end, ct);

        var items = result.Data.ShouldNotBeNull();
        items.Count.ShouldBe(3);
        items.ShouldAllBe(item => item.Url.StartsWith("https://", StringComparison.Ordinal));
        items.ShouldAllBe(item => item.Name.Length > 0);
    }

    [Fact]
    public async Task MissingKeySkipsThatSourceWithoutAnyCall()
    {
        var ct = TestContext.Current.CancellationToken;
        using var rig = new CacheRig(new Dictionary<string, string?>
        {
            ["ProviderKeys:events:serpapi"] = "serp-secret",
            ["ProviderKeys:events:ticketmaster"] = string.Empty,
        });
        var handler = AllSources();
        var service = new EventsService(new StubHttpClientFactory(handler), rig.Fetch);

        var result = await service.SearchAsync("Tokyo", s_start, s_end, ct);

        result.Status.ShouldBe(ProviderStatus.Ok);
        result.Data.ShouldNotBeNull().ShouldHaveSingleItem().Source.ShouldBe("serpapi");
        handler.Requests.ShouldHaveSingleItem().Host.ShouldBe(SerpApiHost);
    }

    [Fact]
    public async Task AllKeysMissingIsUnavailableWithoutAnyCall()
    {
        var ct = TestContext.Current.CancellationToken;
        using var rig = new CacheRig();
        var handler = AllSources();
        var service = new EventsService(new StubHttpClientFactory(handler), rig.Fetch);

        var result = await service.SearchAsync("Tokyo", s_start, s_end, ct);

        result.Status.ShouldBe(ProviderStatus.Unavailable);
        result.Message.ShouldBe("no key set");
        result.Data.ShouldBeNull();
        handler.Calls.ShouldBe(0);
    }

    [Fact]
    public async Task EventsOutsideTheDatesAreDropped()
    {
        var ct = TestContext.Current.CancellationToken;
        using var rig = new CacheRig(new Dictionary<string, string?> { ["ProviderKeys:events:ticketmaster"] = "tm-secret" });
        var handler = HandlerReturning(
            EmptySerpApi,
            TicketmasterEvents(["2026-11-30", "2026-12-02", "2026-12-05"]),
            EmptyPredictHq);
        var service = new EventsService(new StubHttpClientFactory(handler), rig.Fetch);

        var result = await service.SearchAsync("Tokyo", s_start, s_end, ct);

        result.Status.ShouldBe(ProviderStatus.Ok);
        result.Data.ShouldNotBeNull().ShouldHaveSingleItem().Date.ShouldBe("2026-12-02");
    }

    [Fact]
    public async Task EachSourceKeepsAtMostTenEarliestEventsInDateOrder()
    {
        var ct = TestContext.Current.CancellationToken;
        using var rig = new CacheRig(new Dictionary<string, string?> { ["ProviderKeys:events:ticketmaster"] = "tm-secret" });
        var days = Enumerable.Range(1, 12).Reverse().Select(day => "2026-12-" + day.ToString("00", CultureInfo.InvariantCulture));
        var handler = HandlerReturning(EmptySerpApi, TicketmasterEvents(days), EmptyPredictHq);
        var service = new EventsService(new StubHttpClientFactory(handler), rig.Fetch);

        var result = await service.SearchAsync("Tokyo", s_start, new DateOnly(2026, 12, 31), ct);

        var items = result.Data.ShouldNotBeNull();
        items.Count.ShouldBe(10);
        items[0].Date.ShouldBe("2026-12-01");
        items[^1].Date.ShouldBe("2026-12-10");
    }

    [Fact]
    public async Task SourcesAreMergedByDateAndSharedEventsAreLeftForTheAgent()
    {
        var ct = TestContext.Current.CancellationToken;
        using var rig = new CacheRig(s_allKeys);
        var service = new EventsService(new StubHttpClientFactory(AllSources()), rig.Fetch);

        var result = await service.SearchAsync("Tokyo", s_start, s_end, ct);

        var items = result.Data.ShouldNotBeNull();
        string.Join(' ', items.Select(item => item.Name)).ShouldBe("Tokyo Jazz Night Tokyo Jazz Night Tokyo Jazz Night");
        string.Join(' ', items.Select(item => item.Source)).ShouldBe("serpapi ticketmaster predicthq");
    }

    [Fact]
    public async Task ASourceThatFailsDoesNotHideTheOthers()
    {
        var ct = TestContext.Current.CancellationToken;
        using var rig = new CacheRig(s_allKeys);
        var handler = new StubHandler(request => request.RequestUri?.Host switch
        {
            TicketmasterHost => StubHandler.Json("{}", HttpStatusCode.InternalServerError),
            SerpApiHost => StubHandler.Json(SerpApiBody),
            _ => StubHandler.Json(EmptyPredictHq),
        });
        var service = new EventsService(new StubHttpClientFactory(handler), rig.Fetch);

        var result = await service.SearchAsync("Tokyo", s_start, s_end, ct);

        result.Status.ShouldBe(ProviderStatus.Ok);
        result.Data.ShouldNotBeNull().ShouldHaveSingleItem().Source.ShouldBe("serpapi");
    }

    [Fact]
    public async Task ASourceWithNoResultsStillAnswersOkWithAnEmptyList()
    {
        var ct = TestContext.Current.CancellationToken;
        using var rig = new CacheRig(new Dictionary<string, string?> { ["ProviderKeys:events:serpapi"] = "serp-secret" });
        var handler = HandlerReturning(
            """{"error":"Google hasn't returned any results for this query."}""",
            EmptyTicketmaster,
            EmptyPredictHq);
        var service = new EventsService(new StubHttpClientFactory(handler), rig.Fetch);

        var result = await service.SearchAsync("Tokyo", s_start, s_end, ct);

        result.Status.ShouldBe(ProviderStatus.Ok);
        result.Data.ShouldNotBeNull().ShouldBeEmpty();
    }

    [Fact]
    public async Task LimitFromTheOnlyKeyedSourceIsReportedNotUnavailable()
    {
        var ct = TestContext.Current.CancellationToken;
        using var rig = new CacheRig(new Dictionary<string, string?> { ["ProviderKeys:events:ticketmaster"] = "tm-secret" });
        var handler = new StubHandler(_ => StubHandler.Json("{}", HttpStatusCode.TooManyRequests));
        var service = new EventsService(new StubHttpClientFactory(handler), rig.Fetch);

        var result = await service.SearchAsync("Tokyo", s_start, s_end, ct);

        result.Status.ShouldBe(ProviderStatus.Limit);
        handler.Requests.ShouldHaveSingleItem().Host.ShouldBe(TicketmasterHost);
    }

    [Fact]
    public async Task EverySourceFailingReturnsTheFirstFailure()
    {
        var ct = TestContext.Current.CancellationToken;
        using var rig = new CacheRig(s_allKeys);
        var handler = new StubHandler(request => request.RequestUri?.Host switch
        {
            TicketmasterHost => StubHandler.Json("{}", HttpStatusCode.TooManyRequests),
            _ => StubHandler.Json("{}", HttpStatusCode.InternalServerError),
        });
        var service = new EventsService(new StubHttpClientFactory(handler), rig.Fetch);

        var result = await service.SearchAsync("Tokyo", s_start, s_end, ct);

        result.Status.ShouldBe(ProviderStatus.Error);
        result.Data.ShouldBeNull();
    }

    [Fact]
    public async Task RepeatCallIsServedFromTheCache()
    {
        var ct = TestContext.Current.CancellationToken;
        using var rig = new CacheRig(s_allKeys);
        var handler = AllSources();
        var service = new EventsService(new StubHttpClientFactory(handler), rig.Fetch);

        var first = await service.SearchAsync("Tokyo", s_start, s_end, ct);
        var second = await service.SearchAsync("  tokyo ", s_start, s_end, ct);

        handler.Calls.ShouldBe(3);
        second.Status.ShouldBe(ProviderStatus.Ok);
        second.Data.ShouldNotBeNull().Count.ShouldBe(first.Data.ShouldNotBeNull().Count);
    }

    [Fact]
    public async Task RequestsCarryTheCityAndTheDatesAndEachKeyTheWayItsProviderTakesIt()
    {
        var ct = TestContext.Current.CancellationToken;
        using var rig = new CacheRig(s_allKeys);
        string? authorization = null;
        var handler = new StubHandler(request =>
        {
            if (request.RequestUri?.Host == PredictHqHost)
            {
                authorization = request.Headers.Authorization?.ToString();
            }

            return StubHandler.Json("{}");
        });
        var service = new EventsService(new StubHttpClientFactory(handler), rig.Fetch);

        await service.SearchAsync("  Tokyo ", s_start, s_end, ct);

        var serpApi = handler.Requests.Single(uri => uri.Host == SerpApiHost);
        var serpApiQuery = Uri.UnescapeDataString(serpApi.Query);
        serpApiQuery.ShouldContain("engine=google_events");
        serpApiQuery.ShouldContain("q=Events in Tokyo&");
        serpApiQuery.ShouldContain("api_key=serp-secret");

        var ticketmaster = handler.Requests.Single(uri => uri.Host == TicketmasterHost);
        var ticketmasterQuery = Uri.UnescapeDataString(ticketmaster.Query);
        ticketmaster.AbsolutePath.ShouldBe("/discovery/v2/events.json");
        ticketmasterQuery.ShouldContain("city=Tokyo&");
        ticketmasterQuery.ShouldContain("startDateTime=2026-12-01T00:00:00Z");
        ticketmasterQuery.ShouldContain("endDateTime=2026-12-04T23:59:59Z");
        ticketmasterQuery.ShouldContain("apikey=tm-secret");

        var predictHq = handler.Requests.Single(uri => uri.Host == PredictHqHost);
        var predictHqQuery = Uri.UnescapeDataString(predictHq.Query);
        predictHq.AbsolutePath.ShouldBe("/v1/events/");
        predictHqQuery.ShouldContain("q=Tokyo&");
        predictHqQuery.ShouldContain("active.gte=2026-12-01");
        predictHqQuery.ShouldContain("active.lte=2026-12-04");
        predictHqQuery.ShouldNotContain("phq-secret");
        authorization.ShouldBe("Bearer phq-secret");
    }

    private static StubHandler AllSources() => HandlerReturning(SerpApiBody, TicketmasterBody, PredictHqBody);

    private static StubHandler HandlerReturning(string serpApi, string ticketmaster, string predictHq) =>
        new(request => request.RequestUri?.Host switch
        {
            SerpApiHost => StubHandler.Json(serpApi),
            TicketmasterHost => StubHandler.Json(ticketmaster),
            PredictHqHost => StubHandler.Json(predictHq),
            _ => StubHandler.Json("{}", HttpStatusCode.NotFound),
        });

    private static string TicketmasterEvents(IEnumerable<string> dates)
    {
        var index = 0;
        var events = dates.Select(date =>
        {
            index++;
            var number = index.ToString(CultureInfo.InvariantCulture);
            return "{\"name\":\"Event " + number + "\",\"url\":\"https://tm.example/" + number
                + "\",\"dates\":{\"start\":{\"localDate\":\"" + date + "\"}}}";
        });

        return "{\"_embedded\":{\"events\":[" + string.Join(',', events) + "]}}";
    }
}
