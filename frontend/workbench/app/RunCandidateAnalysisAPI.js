import { check } from './RunCandidateAPI.js';
import T from './shared/network/transport.js';
import { ref48 } from './shared/contract/kit.js';

async function read(candidateRef, leaf, signal) {
  check(ref48(candidateRef));
  return T.read('/api/workbench/v1/scheduling/candidates/' + candidateRef + '/' + leaf, {}, { signal, timeout: 60000 });
}
const analysis = (candidateRef, signal) => read(candidateRef, 'analysis', signal);
const adoptions = (candidateRef, signal) => read(candidateRef, 'adoptions', signal);
const RunCandidateAnalysisAPI = { analysis, adoptions };
export { RunCandidateAnalysisAPI, analysis, adoptions };
export default RunCandidateAnalysisAPI;
