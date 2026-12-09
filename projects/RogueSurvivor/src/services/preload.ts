export interface Preparation {
  name: string;
  group: string;
  prepare(attempt: number): Promise<void>;
  fallback?(): void;
}

export async function prepareResources(
  tasks: Preparation[],
  report: (done: number, total: number, status: string) => void,
) {
  let cursor = 0,
    done = 0;
  const failures: string[] = [],
    warnings: string[] = [];
  async function worker() {
    while (cursor < tasks.length) {
      const task = tasks[cursor++];
      for (let attempt = 0; attempt < 2; attempt++) {
        report(
          done,
          tasks.length,
          (attempt ? "正在重试 · " : "") + task.group + " · " + task.name,
        );
        try {
          await task.prepare(attempt);
        } catch (error) {
          if (!attempt) continue;
          if (!task.fallback) {
            failures.push(task.name);
            break;
          }
          task.fallback();
          warnings.push(task.name);
          console.warn("使用备用资源", task.name, error);
        }
        report(++done, tasks.length, task.group);
        break;
      }
    }
  }
  await Promise.all(Array.from({ length: 5 }, worker));
  if (failures.length)
    throw new Error("必要资源准备失败：" + failures.join("、"));
  return warnings;
}

export async function startup(
  tasks: Preparation[],
  enter: (warnings: string[]) => void | Promise<void>,
) {
  const panel = document.querySelector<HTMLElement>("#startup")!;
  const progress = panel.querySelector("progress")!;
  const count = panel.querySelector("output")!;
  const status = panel.querySelector("p")!;
  try {
    const warnings = await prepareResources(tasks, (done, total, label) => {
      progress.max = total;
      progress.value = done;
      count.textContent = done + " / " + total;
      status.textContent = label;
    });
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
    const retry = panel.querySelector("button")!;
    retry.hidden = false;
    retry.onclick = () => location.reload();
    throw error;
  }
}
