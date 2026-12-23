import React from './shared/runtime/react.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import WorkbenchFormat from './WorkbenchFormat.js';

const countText = (value) => WorkbenchFormat.number(value, { digits: 0 });

// 五档四色影响汇总条：传 onSelectTier 为交互筛选芯片态，不传为静态徽章态；
// summary 为 null（如分面切换读取新计数期间）时只显档位名，不误显 0 批。
function ImpactSummaryStrip({ summary, activeTier, onSelectTier, ariaLabel, disabled = false }) {
  const tiers = Object.keys(WorkbenchTerms.plan_impact_color_tiers);
  const locked = Boolean(disabled);
  const allText = summary ? '全部 ' + countText(tiers.reduce((sum, tier) => sum + summary[tier], 0)) + ' 批' : '全部';
  return (
    <div
      className="wb-impact-summary"
      role={onSelectTier ? 'group' : 'region'}
      aria-label={ariaLabel || '影响档位统计'}
    >
      {onSelectTier && (
        <button
          type="button"
          className={'wb-tier-chip' + (activeTier === 'all' ? ' active' : '')}
          aria-pressed={activeTier === 'all'}
          disabled={locked}
          onClick={() => onSelectTier('all')}
        >
          {allText}
        </button>
      )}
      {tiers.map((tier) => {
        const label = WorkbenchTerms.plan_impact_color_tiers[tier];
        const text = summary ? label + ' ' + countText(summary[tier]) + ' 批' : label;
        return onSelectTier ? (
          <button
            type="button"
            key={tier}
            className={'rd-badge rd-tier-' + tier + ' wb-tier-chip' + (activeTier === tier ? ' active' : '')}
            data-color-tier={tier}
            aria-pressed={activeTier === tier}
            disabled={locked}
            onClick={() => onSelectTier(tier)}
          >
            {text}
          </button>
        ) : (
          <span key={tier} className={'rd-badge rd-tier-' + tier + ' wb-tier-badge'} data-color-tier={tier}>
            {text}
          </span>
        );
      })}
    </div>
  );
}

// 批次影响徽章组：试调结果、方案对比「交期与未排」/「方案差异」及值班台候选行共用；
// machineChangeCount 仅在后端可比较且 > 0 时展示「换设备 N 道」，不可比时后端交 null，绝不渲染 0 道噪音徽章。
function ImpactBadges({
  tier,
  priority,
  isPinned,
  stillOverdue,
  dueDateChanged,
  attributionKind,
  reasonCode,
  machineChangeCount,
  showAttribution = true,
}) {
  const tierLabel = WorkbenchTerms.plan_impact_color_tiers[tier];
  const rushLabel = priority === 'critical' || priority === 'urgent' ? WorkbenchTerms.batch_priorities[priority] : null;
  const attribution = showAttribution && attributionKind && WorkbenchTerms.plan_impact_attributions[attributionKind];
  const reason = reasonCode && WorkbenchTerms.plan_impact_reasons[reasonCode];
  const showMachines = machineChangeCount !== null && machineChangeCount > 0;
  return (
    <div className="rd-impact-badges" data-impact-badges>
      <span className={'rd-badge rd-tier-' + tier} data-color-tier={tier}>
        {tierLabel}
      </span>
      {rushLabel && (
        <span className="rd-badge" data-impact-rush={priority}>
          {rushLabel}
        </span>
      )}
      {isPinned && (
        <span className="rd-badge" data-impact-pinned>
          已钉死
        </span>
      )}
      {stillOverdue && (
        <span className="rd-badge" data-impact-still-overdue>
          仍超期
        </span>
      )}
      {dueDateChanged && (
        <span className="rd-badge" data-impact-due-changed>
          交期已改
        </span>
      )}
      {attribution && (
        <span className="rd-badge" data-impact-attribution={attributionKind}>
          {attribution}
        </span>
      )}
      {reason && (
        <span className="rd-badge" data-impact-reason={reasonCode}>
          {reason}
        </span>
      )}
      {showMachines && (
        <span className="rd-badge" data-impact-machine-changes>
          {'换设备 ' + countText(machineChangeCount) + ' 道'}
        </span>
      )}
    </div>
  );
}

export { ImpactSummaryStrip, ImpactBadges };
