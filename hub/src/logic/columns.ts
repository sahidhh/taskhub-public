// Task column after a run ends.
// Returns the new column, or null when the task does not move. A run end moves
// the task only while it is still in Run or Review: a manual move wins.
export function columnAfter(result: string, currentColumn: string | null): string | null {
  if (currentColumn !== "run" && currentColumn !== "review") return null;
  switch (result) {
    case "review":
      return "review";
    case "done":
      return "done";
    case "rejected":
    case "failed":
      return "plan";
    case "cancelled":
      // Stays where it was; a cancel from Run goes to Ready.
      return currentColumn === "run" ? "ready" : null;
    default:
      return null;
  }
}
