/**
 * 入场与局部切换动效控制器：
 * - 整页入场（scope = 'root'）：每次打开/切回界面或侧边栏切换会话时播放一次（约 2 秒）；
 * - 局部切换（scope = 'overview' | 'share' | 'sessions' | 'custom-date'）：仅在点击对应切换按钮时
 *   作用于该块 DOM（不影响页面其余区域）；
 * - 动画结束或发生新的用户交互后立即移除 `.is-entering`，绝不误触发、绝不残留状态。
 */

export type AnimationScope = 'root' | 'overview' | 'share' | 'sessions' | 'custom-date';

const FULL_ENTRANCE_MS = 2050;
const CUSTOM_DATE_MS = 380;
const DONUT_SWEEP_MS = 1780;
const DONUT_EASE_POWER = 2.15;
const COUNT_UP_DURATION_MS = 1750;

const COUNT_RE = /^(\d[\d,]*(?:\.\d+)?)([KMB%]?)$/;

interface CountJob {
  el: Element;
  originalText: string;
  target: number;
  decimals: number;
  useComma: boolean;
  suffix: string;
}

function prefersReducedMotion(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    return false;
  }
  return window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}

function formatAnimatedNumber(value: number, decimals: number, useComma: boolean, suffix: string): string {
  if (decimals > 0) {
    const fixed = value.toFixed(decimals);
    if (!useComma) return `${fixed}${suffix}`;
    const [intPart, fracPart] = fixed.split('.');
    const grouped = Number(intPart).toLocaleString('en-US');
    return `${grouped}.${fracPart}${suffix}`;
  }
  const rounded = Math.round(value);
  return `${useComma ? rounded.toLocaleString('en-US') : String(rounded)}${suffix}`;
}

export class EntranceController {
  private armedScope: AnimationScope | null = 'root';
  private playing = false;
  private activeTarget: HTMLElement | null = null;
  private timer: ReturnType<typeof setTimeout> | null = null;
  private countRaf: number | null = null;
  private activeAnimations: Animation[] = [];
  private activeCountJobs: CountJob[] = [];
  private onFinishCallback: (() => void) | null = null;

  get isArmed(): boolean {
    return this.armedScope !== null;
  }

  get currentArmedScope(): AnimationScope | null {
    return this.armedScope;
  }

  get isPlaying(): boolean {
    return this.playing;
  }

  arm(scope: AnimationScope = 'root'): void {
    // 整页入场优先级最高，不被局部切换覆盖
    if (this.armedScope === 'root' && scope !== 'root') {
      return;
    }
    this.armedScope = scope;
  }

  /**
   * 消费已武装状态并在目标作用域 DOM 上启动一次动效。
   */
  consumeAndPlay(root: HTMLElement, onFinish?: () => void): boolean {
    const scope = this.armedScope;
    if (!scope) return false;
    this.armedScope = null;

    const target =
      scope === 'root'
        ? root
        : root.querySelector<HTMLElement>(`[data-anim-scope="${scope}"]`);
    if (!target) {
      return false;
    }
    return this.start(target, scope, false, onFinish);
  }

  /**
   * 适用于 Electron keep-alive iframe 从隐藏重新回到可见时，
   * 在现有整页 DOM 上直接重播一次入场动画而不重建 innerHTML。
   */
  replayOnCurrentDom(root: HTMLElement, onFinish?: () => void): boolean {
    this.armedScope = null;
    return this.start(root, 'root', true, onFinish);
  }

  /**
   * 立即终止进行中的动效并恢复全部元素到最终静态值。
   */
  cancel(root?: HTMLElement): void {
    this.clearTimersAndJobs();
    this.playing = false;
    this.onFinishCallback = null;
    if (this.activeTarget) {
      this.activeTarget.classList.remove('is-entering');
      this.activeTarget = null;
    }
    if (root) {
      root.classList.remove('is-entering');
    }
  }

  private start(
    target: HTMLElement,
    scope: AnimationScope,
    forceReflow: boolean,
    onFinish?: () => void,
  ): boolean {
    this.clearTimersAndJobs();
    if (this.activeTarget && this.activeTarget !== target) {
      this.activeTarget.classList.remove('is-entering');
      this.activeTarget = null;
    }

    if (prefersReducedMotion()) {
      this.playing = false;
      target.classList.remove('is-entering');
      return false;
    }

    if (forceReflow) {
      target.classList.remove('is-entering');
      void target.offsetWidth;
    }

    this.playing = true;
    this.activeTarget = target;
    this.onFinishCallback = onFinish ?? null;
    target.classList.add('is-entering');

    const isImmediateScope = scope === 'share' || scope === 'sessions';
    const donutBaseDelay = isImmediateScope ? 20 : 120;
    const countUpDelay = isImmediateScope ? 20 : 100;
    const totalMs = scope === 'custom-date' ? CUSTOM_DATE_MS : FULL_ENTRANCE_MS;

    if (scope !== 'custom-date') {
      this.animateDonutArcs(target, donutBaseDelay);
      this.animateCountUps(target, countUpDelay);
    }

    this.timer = setTimeout(() => {
      this.timer = null;
      this.finish();
    }, totalMs);

    return true;
  }

  private finish(): void {
    const cb = this.onFinishCallback;
    const target = this.activeTarget;
    this.onFinishCallback = null;
    this.activeTarget = null;
    this.clearTimersAndJobs();
    this.playing = false;
    if (target) {
      target.classList.remove('is-entering');
    }
    if (cb) {
      cb();
    }
  }

  private clearTimersAndJobs(): void {
    if (this.timer !== null) {
      clearTimeout(this.timer);
      this.timer = null;
    }
    if (this.countRaf !== null) {
      cancelAnimationFrame(this.countRaf);
      this.countRaf = null;
    }
    for (const anim of this.activeAnimations) {
      try {
        anim.cancel();
      } catch {
        // ignore detached animation
      }
    }
    this.activeAnimations = [];

    for (const job of this.activeCountJobs) {
      if (job.el.isConnected) {
        job.el.textContent = job.originalText;
      }
    }
    this.activeCountJobs = [];
  }

  /**
   * 通过逆缓出时间映射将多段 SVG 圆弧拼接为一条流畅的 360° 顺时针缓出笔触。
   */
  private animateDonutArcs(scopeEl: HTMLElement, baseDelayMs: number): void {
    const segs = Array.from(scopeEl.querySelectorAll<SVGCircleElement>('.donut-seg[data-arc-dash]'));
    if (segs.length === 0) return;

    const invEase = (frac: number): number => {
      const clamped = Math.max(0, Math.min(1, frac));
      return 1 - Math.pow(1 - clamped, 1 / DONUT_EASE_POWER);
    };

    const singleSegment = segs.length === 1;

    for (const seg of segs) {
      if (typeof seg.animate !== 'function') continue;
      const startFrac = Number(seg.dataset.arcStart ?? '0');
      const endFrac = Number(seg.dataset.arcEnd ?? '1');
      const dashLen = Number(seg.dataset.arcDash ?? '0');
      const circ = Number(seg.dataset.arcCirc ?? '421');
      if (!Number.isFinite(dashLen) || dashLen <= 0 || !Number.isFinite(circ) || circ <= 0) {
        continue;
      }

      const t0 = singleSegment ? 0 : invEase(startFrac) * DONUT_SWEEP_MS;
      const t1 = singleSegment ? DONUT_SWEEP_MS : invEase(endFrac) * DONUT_SWEEP_MS;
      const delay = baseDelayMs + t0;
      const duration = Math.max(48, t1 - t0);
      const easing = singleSegment ? 'cubic-bezier(0.22, 1, 0.36, 1)' : 'linear';

      try {
        const anim = seg.animate(
          [
            { strokeDasharray: `0 ${circ.toFixed(2)}` },
            { strokeDasharray: `${dashLen.toFixed(2)} ${circ.toFixed(2)}` },
          ],
          {
            duration,
            delay,
            easing,
            fill: 'both',
          },
        );
        this.activeAnimations.push(anim);
      } catch {
        // Fallback silently to static SVG stroke-dasharray
      }
    }
  }

  /**
   * 平滑数字递增（easeOutCubic），保留原单位与小数位，结束必定锁回原字符串。
   */
  private animateCountUps(scopeEl: HTMLElement, delayMs: number): void {
    const nodes = scopeEl.querySelectorAll<Element>('[data-count-up]');
    const jobs: CountJob[] = [];

    for (const el of nodes) {
      const raw = (el.textContent ?? '').trim();
      const match = COUNT_RE.exec(raw);
      if (!match || !match[1]) continue;
      const numStr = match[1];
      const suffix = match[2] ?? '';
      const target = Number(numStr.replace(/,/g, ''));
      if (!Number.isFinite(target) || target <= 0) continue;
      const dotIdx = numStr.indexOf('.');
      const decimals = dotIdx >= 0 ? numStr.length - dotIdx - 1 : 0;
      const useComma = numStr.includes(',');
      jobs.push({
        el,
        originalText: raw,
        target,
        decimals,
        useComma,
        suffix,
      });
    }

    if (jobs.length === 0) return;
    this.activeCountJobs = jobs;

    for (const job of jobs) {
      job.el.textContent = formatAnimatedNumber(0, job.decimals, job.useComma, job.suffix);
    }

    const startTime = performance.now() + delayMs;

    const tick = (now: number): void => {
      if (!this.playing) return;
      const elapsed = now - startTime;
      if (elapsed <= 0) {
        this.countRaf = requestAnimationFrame(tick);
        return;
      }
      const progress = Math.min(1, elapsed / COUNT_UP_DURATION_MS);
      const eased = 1 - Math.pow(1 - progress, 3);

      for (const job of jobs) {
        if (!job.el.isConnected) continue;
        if (progress >= 1) {
          job.el.textContent = job.originalText;
        } else {
          job.el.textContent = formatAnimatedNumber(
            job.target * eased,
            job.decimals,
            job.useComma,
            job.suffix,
          );
        }
      }

      if (progress < 1) {
        this.countRaf = requestAnimationFrame(tick);
      } else {
        this.countRaf = null;
        this.activeCountJobs = [];
      }
    };

    this.countRaf = requestAnimationFrame(tick);
  }
}
