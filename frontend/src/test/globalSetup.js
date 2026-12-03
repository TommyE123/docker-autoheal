// Runs once in the main process before worker pools start, so setting TZ
// here (unlike setupFiles or test.env) actually reaches Date in every pool.
// LC_ALL does the same for the default Intl locale, which the timestamp
// formatting tests assume is en-US.
// See https://vitest.dev/guide/common-errors#time-zone-does-not-change-in-worker-threads
export default function () {
  process.env.TZ = "UTC";
  process.env.LC_ALL = "en_US.UTF-8";
}
