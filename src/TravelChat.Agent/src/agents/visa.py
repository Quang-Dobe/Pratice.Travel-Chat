from src.agents.base import AgentSpec, ToolSpec

SPEC = AgentSpec(
    domain="visa",
    name="visa_agent",
    description=(
        "Looks up the visa rule for the traveller's passport and the travel advisory for a "
        "destination."
    ),
    when_to_use="the user asks about visa or entry rules, or a travel advisory.",
    how_to_use=(
        "Send one request naming the destination and whether the visa, the advisory or both are "
        "wanted. Never name a nationality: the app knows it."
    ),
    tools=(
        ToolSpec(
            "visa__briefing",
            "Looks up the visa rule for the traveller's passport and the government travel "
            "advisory of a destination. The app knows the passport and shows the sources "
            "itself. If it reports that no nationality is known, pass that on in your summary.",
        ),
    ),
    tier="helper",
    max_calls=1,
)
