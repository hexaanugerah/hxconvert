/**
 * A job that reached one of these states will not change again, so polling can
 * stop and the UI should show a final action instead of a spinner. Cancelled is
 * terminal too: the worker keeps its uploads for a retry but the job itself is
 * finished.
 */
export function isTerminalStatus(status: string | undefined): boolean {
  return (
    status === "completed" ||
    status === "failed" ||
    status === "cancelled" ||
    status === "expired"
  );
}
