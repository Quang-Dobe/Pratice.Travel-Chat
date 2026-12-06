using System.Diagnostics.CodeAnalysis;

namespace TravelChat.Query.Features.Events;

[SuppressMessage("Design", "CA1056:URI-like properties should not be strings", Justification = "Serialised as a plain string in the JSON contract.")]
public sealed record EventItem(string Name, string Date, string Place, string Url, string Source);
