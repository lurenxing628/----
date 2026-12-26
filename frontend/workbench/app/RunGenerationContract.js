import {
  OBJECTIVE_LABELS as labels,
  SEARCH_DEPTH_TIER_LABELS as depthTiers,
} from './shared/generated/workbench-terms.generated.js';

const text = (value) => typeof value === 'string';
const own = (table, value) => text(value) && Object.prototype.hasOwnProperty.call(table, value);
const searchDepthTier = (value) => own(depthTiers, value);
const depthTierLabel = (value) => depthTiers[value];
const objective = (value) => own(labels, value);
const objectiveLabel = (value) => labels[value] || '其他优化目标';
const RunGenerationContract = Object.freeze({ depthTiers, searchDepthTier, depthTierLabel, objective, objectiveLabel });
export { RunGenerationContract, depthTiers, searchDepthTier, depthTierLabel, objective, objectiveLabel };
export default RunGenerationContract;
