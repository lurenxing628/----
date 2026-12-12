import React from './shared/runtime/react.js';
import APSResourceFile from './ResourceFileContract.js';
import { ResourceFileActionFlow } from './ResourceMaterialActions.jsx';

function ResourceFileActions({ kind, ...props }) {
  const category = props.request && props.request.scope ? props.request.scope.category : undefined;
  const contract = React.useMemo(() => APSResourceFile.create(kind, category), [kind, category]);
  return <ResourceFileActionFlow key={kind + ':' + (category || '')} {...props} contract={contract} />;
}

export { ResourceFileActions };
export default ResourceFileActions;
