/**
 * Legacy demo SSE (`GET /kb/run-full-pipeline`) removed.
 * Use startGovernedKbRun / subscribeToKbRunEvents from kbPipelineApi.js.
 */

export async function streamKbPipeline() {
  throw new Error(
    'Legacy /kb/run-full-pipeline is removed. Use startGovernedKbRun from kbPipelineApi.js.',
  );
}
