// 无票/未确认多页读取的唯一夹断首读原语：
// - 无快照票且目标页 > 1 时，先读第 1 页；
// - 直接消费服务端已交付的 page.pages 夹断目标页（不在前端重算总页数）；
// - 夹断到第 1 页直接返回首读响应；否则钉住首读返回的 snapshot_ref 再读目标页；
// - 已持票时直接单次请求。
async function readPagedPage({ page, snapshotRef, load, readPages = (response) => response.data.page.pages }) {
  if (page > 1 && !snapshotRef) {
    const first = await load(1, undefined);
    const targetPage = Math.min(page, readPages(first));
    if (targetPage === 1) return { response: first, page: 1 };
    const response = await load(targetPage, first.meta.snapshot_ref);
    return { response, page: targetPage };
  }
  const response = await load(page, snapshotRef);
  return { response, page };
}

export { readPagedPage };
