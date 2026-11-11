import { describe, expect, it, vi } from "vitest";

import { createPollingLoader } from "./footprintLoader";

/** 手动控制 resolve/reject，模拟耗时超过轮询间隔的慢请求。 */
function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

describe("createPollingLoader", () => {
  it("慢请求在途时跳过后续轮询，且首个结果不会被丢弃", async () => {
    const pending = deferred<number>();
    const fetcher = vi.fn(() => pending.promise);
    const onData = vi.fn();
    const onError = vi.fn();
    const loader = createPollingLoader(fetcher, onData, onError);

    // 模拟 POLL_MS 到期时上一轮仍在途：旧实现的第二轮会让首轮结果过期。
    const first = loader.load();
    await loader.load();

    expect(fetcher).toHaveBeenCalledTimes(1);
    pending.resolve(42);
    await first;
    expect(onData).toHaveBeenCalledWith(42);
    expect(onError).not.toHaveBeenCalled();
  });

  it("一轮完成后下一轮可以重新发起请求", async () => {
    const fetcher = vi
      .fn<() => Promise<number>>()
      .mockResolvedValueOnce(1)
      .mockResolvedValueOnce(2);
    const onData = vi.fn();
    const loader = createPollingLoader(fetcher, onData, vi.fn());

    await loader.load();
    await loader.load();

    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(onData).toHaveBeenNthCalledWith(1, 1);
    expect(onData).toHaveBeenNthCalledWith(2, 2);
  });

  it("取消后在途结果不得写入状态", async () => {
    const pending = deferred<number>();
    const onData = vi.fn();
    const loader = createPollingLoader(() => pending.promise, onData, vi.fn());

    const first = loader.load();
    loader.cancel();
    pending.resolve(7);
    await first;

    expect(onData).not.toHaveBeenCalled();
    await loader.load();
    expect(onData).not.toHaveBeenCalled();
  });

  it("AbortError 是预期取消，不触发错误回调", async () => {
    const abort = new Error("aborted");
    abort.name = "AbortError";
    const fetcher = vi.fn<() => Promise<number>>().mockRejectedValue(abort);
    const onError = vi.fn();
    const loader = createPollingLoader(fetcher, vi.fn(), onError);

    await loader.load();

    expect(onError).not.toHaveBeenCalled();
  });

  it("普通错误上报后释放 in-flight，下一轮仍可重试", async () => {
    const fetcher = vi
      .fn<() => Promise<number>>()
      .mockRejectedValueOnce(new Error("boom"))
      .mockResolvedValueOnce(9);
    const onData = vi.fn();
    const onError = vi.fn();
    const loader = createPollingLoader(fetcher, onData, onError);

    await loader.load();
    expect(onError).toHaveBeenCalledWith("boom");
    await loader.load();
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(onData).toHaveBeenCalledWith(9);
  });
});
