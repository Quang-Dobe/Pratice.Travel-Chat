from src.agents.base import AgentSpec, ToolSpec

SPEC = AgentSpec(
    domain="events",
    name="events_agent",
    description="Finds the events on at a destination during the trip.",
    when_to_use="the user asks what events are on at a destination.",
    how_to_use=(
        "Send one request naming the destination and the trip's start and end dates as yyyy-MM-dd."
    ),
    tools=(
        ToolSpec(
            "events__briefing",
            "Lists the events at a destination between a start and an end date (yyyy-MM-dd). "
            "The app shows the sources itself. If it reports that no trip dates are known, "
            "say so in your summary.",
        ),
    ),
    tier="helper",
    max_calls=1,
)
