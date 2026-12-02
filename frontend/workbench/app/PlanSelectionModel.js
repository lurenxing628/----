function defaultPlan(plans) {
  return plans.length > 0 ? plans[0] : null;
}
const PlanSelectionModel = { defaultPlan };
export { PlanSelectionModel, defaultPlan };
export default PlanSelectionModel;
