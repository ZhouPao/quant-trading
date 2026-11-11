/**
 * 足迹图轮询调度器（M2-14 竞态修复）。
 *
 * 职责：把「发起请求 → 写状态」的时序收敛到一个可单测的纯调度器，
 * 供 App.tsx 的 footprint effect 使用，不依赖 React / DOM。
 *
 * 背景：/api/footprint 需读取逐笔 parquet 并聚合，耗时可能超过轮询间隔
 * (POLL_MS=5s)。旧实现每轮轮询递增序号并让上一轮结果过期，导致请求比
 * 轮询慢时每一轮结果都被下一轮判为过期而丢弃，页面永远停在空态。
 *
 * 不变量：同一时刻最多一个在途请求；在途时后续轮询直接跳过；cancel 后
 * 在途请求的结果/错误都不得写入状态；AbortError 属于预期取消，不算错误。
 *
 * 调用方：web/src/App.tsx 的「足迹图数据」useEffect。
 */
export type PollingLoader = {
  /** 发起一轮加载；在途或已取消时为空操作。 */
  load: () => Promise<void>;
  /** 标记取消（effect cleanup 调用），阻止在途结果写状态。 */
  cancel: () => void;
};

/**
 * 创建「在途跳过」的轮询加载器。
 *
 * 参数：
 *   fetcher —— 单次请求（由调用方绑定 AbortSignal 与 bar）。
 *   onData  —— 成功回调，仅未取消时触发。
 *   onError —— 失败回调，仅未取消且非 AbortError 时触发。
 * 返回：{ load, cancel }；load 可安全地被 setInterval 反复调用。
 * 边界：fetcher 抛 AbortError 时静默返回（视图切换/卸载的正常路径）；
 *   finally 一定释放 inflight，避免一次异常让轮询永久停摆。
 */
export function createPollingLoader<T>(
  fetcher: () => Promise<T>,
  onData: (value: T) => void,
  onError: (message: string) => void,
): PollingLoader {
  let cancelled = false;
  let inflight = false;

  const load = async (): Promise<void> => {
    if (cancelled || inflight) return;
    inflight = true;
    try {
      const value = await fetcher();
      if (!cancelled) onData(value);
    } catch (err) {
      if ((err as Error).name === "AbortError") return;
      if (!cancelled) onError((err as Error).message);
    } finally {
      inflight = false;
    }
  };

  return { load, cancel: () => { cancelled = true; } };
}
