export interface Preparation {
  name: string;
  group: string;
  prepare(attempt: number): Promise<void>;
  fallback?(): void;
}

type Report = (done: number, total: number, status: string) => void;

/** A failed required item can be retried without rebuilding textures or re-decoding audio. */
export function preparationSession(tasks: Preparation[]) {
  const completed = new Set<Preparation>();
  const warnings: string[] = [];
  let retrying = false;
  return async (report: Report) => {
    const pending = tasks.filter((task) => !completed.has(task));
    const failures: string[] = [];
    let cursor = 0;
    async function worker() {
      while (cursor < pending.length) {
        const task = pending[cursor++];
        for (let attempt = 0; attempt < 2; attempt++) {
          report(
            completed.size,
            tasks.length,
            (retrying || attempt ? "正在重试 · " : "") +
              task.group +
              " · " +
              task.name,
          );
          try {
            await task.prepare(retrying ? 1 : attempt);
          } catch (error) {
            if (!attempt) continue;
            if (!task.fallback) {
              failures.push(task.name);
              break;
            }
            try {
              task.fallback();
            } catch {
              failures.push(task.name);
              break;
            }
            warnings.push(task.name);
            console.warn("使用备用资源", task.name, error);
          }
          completed.add(task);
          report(completed.size, tasks.length, task.group);
          break;
        }
      }
    }
    await Promise.all(
      Array.from({ length: Math.min(5, pending.length) }, worker),
    );
    if (failures.length) {
      retrying = true;
      throw new Error("必要资源准备失败：" + failures.join("、"));
    }
    return warnings;
  };
}

export function prepareResources(tasks: Preparation[], report: Report) {
  return preparationSession(tasks)(report);
}

export async function startup(
  tasks: Preparation[],
  enter: (warnings: string[]) => void | Promise<void>,
) {
  const panel = document.querySelector<HTMLElement>("#startup")!;
  const progress = panel.querySelector("progress")!;
  const count = panel.querySelector("output")!;
  const status = panel.querySelector("p")!;
  const retry = panel.querySelector("button")!;
  const run = preparationSession(tasks);
  let warnings: string[];
  for (;;) {
    try {
      warnings = await run((done, total, label) => {
        progress.max = total;
        progress.value = done;
        count.textContent = done + " / " + total;
        status.textContent = label;
      });
      break;
    } catch (error) {
      status.textContent = String(error);
      retry.textContent = "重试失败资源";
      retry.hidden = false;
      retry.focus();
      await new Promise<void>((resolve) =>
        retry.addEventListener("click", () => resolve(), { once: true }),
      );
      retry.hidden = true;
    }
  }
  try {
    status.textContent = "准备完成";
    await enter(warnings);
    // Let the browser paint the confirmed final count before revealing the menu.
    await new Promise<void>((resolve) =>
      requestAnimationFrame(() => requestAnimationFrame(() => resolve())),
    );
    performance.mark("startup-ready");
    panel.remove();
  } catch (error) {
    status.textContent = String(error);
    retry.textContent = "重新加载";
    retry.hidden = false;
    retry.onclick = () => location.reload();
    throw error;
  }
}
