import { useEffect, useRef, useState } from 'react';
import type { CSSProperties } from 'react';
import { assets } from './assets';
import { small } from './small';
import { pick } from './draw';
import type { Textures } from './draw';
import { WIDTH, HEIGHT } from './scene';
import { captioned, playback, heightOf, type Composition } from './stage';
import { scenes } from './scenes';
import type { SceneName } from './scenes';

const cache = new Map<string, Promise<HTMLImageElement>>();
function texture(url: string) {
  let task = cache.get(url);
  if (!task) {
    const image = new Image();
    image.src = url;
    task = image
      .decode()
      .then(() => image)
      .catch((error) => {
        cache.delete(url);
        throw error;
      });
    cache.set(url, task);
  }
  return task;
}

export interface VisualProps {
  scene: SceneName | Composition;
  className?: string;
  style?: CSSProperties;
  theme?: 'light' | 'dark' | 'auto';
  interactive?: boolean;
  /** Show the captions. Stories show them unless they say `captions: false`. */
  headline?: boolean;
  /** List the parts of the story under the picture, each as a button that jumps to it. Off by default,
   * because the captions already tell where the story is. */
  chapters?: boolean;
  /** Pin a deterministic frame in seconds for testing, posters or scroll-driven playback. */
  time?: number;
  /** Called when a chapter is chosen while `time` is pinned. */
  onSeek?: (time: number) => void;
  images?: Partial<typeof assets>;
  label?: string;
}

// The page decides about font and colour, so the list fits a light and a dark page.
const CHAPTERS: CSSProperties = {
  display: 'grid',
  gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 132px), 1fr))',
  gap: '14px 18px',
  alignItems: 'start',
  marginTop: 14,
};
const CHAPTER: CSSProperties = {
  appearance: 'none',
  display: 'block',
  width: '100%',
  margin: 0,
  padding: 0,
  border: 0,
  background: 'none',
  color: 'inherit',
  font: 'inherit',
  fontSize: 14,
  lineHeight: 1.4,
  letterSpacing: 'inherit',
  textAlign: 'left',
  cursor: 'pointer',
};
const TRACK: CSSProperties = {
  display: 'block',
  height: 3,
  marginBottom: 9,
  borderRadius: 2,
  overflow: 'hidden',
  background: 'color-mix(in srgb, currentColor 16%, transparent)',
};
const FILL: CSSProperties = {
  display: 'block',
  height: '100%',
  borderRadius: 2,
  background: '#84c616',
  transform: 'scaleX(0)',
  transformOrigin: 'left',
};

/** Width through height. The walkthrough has a wide and a tall shape and no height of its own. */
const shape = (data: Composition, headline?: boolean) =>
  'crop' in data && data.crop
    ? 1000 / heightOf(data, headline)
    : (('aspect' in data ? data.aspect : undefined) ?? WIDTH / HEIGHT);

export function DstackVisual({
  scene,
  className,
  style,
  theme = 'auto',
  interactive = true,
  headline,
  chapters = false,
  time,
  onSeek,
  images,
  label,
}: VisualProps) {
  const element = useRef<HTMLCanvasElement>(null);
  const data = typeof scene === 'string' ? scenes[scene] : scene;
  const [failed, setFailed] = useState(false);
  const clock = useRef(time);
  const pin = useRef<() => void>(() => {});
  const list = useRef<HTMLDivElement>(null);
  const jump = useRef<(time: number) => void>(() => {});
  const parts = chapters && interactive && 'draw' in data ? data.chapters : undefined;
  useEffect(() => {
    clock.current = time;
    pin.current();
  }, [time]);
  useEffect(() => {
    const canvas = element.current;
    const c = canvas?.getContext('2d');
    if (!canvas || !c) return;
    const draw = playback(data);
    let pointer: [number, number] | undefined;
    const story = 'draw' in data ? data : undefined;
    const textures: Textures = {};
    const wanted = new Set<string>();
    const motion = window.matchMedia('(prefers-reduced-motion: reduce)');
    const scheme = window.matchMedia('(prefers-color-scheme: dark)');
    const root = document.documentElement;
    let font: string | undefined;
    let visible = false,
      cancelled = false;
    let frame = 0,
      elapsed = 0,
      last = 0,
      chosen: number | undefined,
      highlight: string | undefined;
    let clearTimer = 0;
    setFailed(false);
    const night = () => {
      const choice = theme === 'auto' ? root.dataset.theme : theme;
      return choice ? choice === 'dark' : scheme.matches;
    };
    const needed = (dark = night()) =>
      'assets' in data
        ? (dark && data.darkAssets) || data.assets
        : [...new Set(data.parts.map((n) => n.model)), 'railx' as const, 'raily' as const];
    const ready = () => needed().every((id) => textures[id]);
    /** Load the pictures of the current theme. The other theme follows when the page switches. */
    function load() {
      const ids = needed().filter((id) => !wanted.has(id));
      if (!ids.length) return;
      ids.forEach((id) => wanted.add(id));
      Promise.all(
        ids.map(async (id) => {
          const own = images?.[id],
            plain = own ?? assets[id];
          if (!plain) throw Error('No picture for ' + id);
          // Old browsers cannot read the small picture, so they get the plain one.
          textures[id] = await (own || !small[id]
            ? texture(plain)
            : texture(small[id]).catch(() => texture(plain)));
        }),
      )
        .then(() => {
          if (cancelled || !ready()) return;
          resize();
          // The picture may arrive after the canvas has left the screen, so draw it once anyway.
          render();
          refresh();
        })
        .catch(() => {
          if (!cancelled) setFailed(true);
        });
    }
    function restyle() {
      if (wanted.size) load();
      if (ready()) render();
      else if (canvas) c?.clearRect(0, 0, canvas.width, canvas.height);
    }
    function render() {
      if (cancelled || !c || !ready()) return;
      const dark = night();
      const still = motion.matches && clock.current === undefined;
      const now = clock.current ?? (still ? chosen : elapsed);
      draw(c, textures, now ?? 0, {
        pointer,
        dark,
        focus: highlight,
        font,
        headline,
        small: c.canvas.clientWidth < 500,
        still: still && now === undefined,
      });
      if (story) progress(now === undefined ? story.posterTime : now % story.seconds, still);
    }
    /** Fill the lines above the chapters. */
    function progress(now: number, still: boolean) {
      const marks = story?.chapters;
      if (!marks || !list.current) return;
      [...list.current.children].forEach((item, i) => {
        const from = marks[i].at,
          to = marks[i + 1]?.at ?? story.seconds;
        const share =
          still && now >= from && now < to ? 1 : Math.min(1, Math.max(0, (now - from) / (to - from)));
        const active = now >= from && now < to;
        (item.firstElementChild!.firstElementChild as HTMLElement).style.transform =
          'scaleX(' + (active ? share : 0) + ')';
        if (active) item.setAttribute('aria-current', 'step');
        else item.removeAttribute('aria-current');
      });
    }
    jump.current = (at) => {
      const marks = story?.chapters ?? [];
      const next = marks.find((v) => v.at > at)?.at ?? story?.seconds ?? at;
      elapsed = at;
      // Without motion a chapter shows its last picture, where everything has happened.
      chosen = next - 0.7;
      refresh();
    };
    function run(now: number) {
      if (now - last >= 32) {
        if (last) elapsed += Math.min(0.1, (now - last) / 1000);
        last = now;
        render();
      }
      frame = requestAnimationFrame(run);
    }
    function refresh() {
      cancelAnimationFrame(frame);
      last = 0;
      if (cancelled || !visible || document.hidden || !ready()) return;
      render();
      if (!motion.matches && clock.current === undefined) frame = requestAnimationFrame(run);
    }
    pin.current = refresh;
    function resize() {
      if (!canvas) return;
      font = getComputedStyle(canvas).fontFamily || undefined;
      const width = Math.min(
        2100,
        Math.ceil(canvas.clientWidth * Math.max(1.5, window.devicePixelRatio || 1)),
      );
      const aspect = (canvas.clientWidth < 500 ? story?.mobileAspect : undefined) ?? shape(data, headline);
      if (width > 0 && (width !== canvas.width || Math.round(width / aspect) !== canvas.height)) {
        canvas.width = width;
        canvas.style.aspectRatio = String(aspect);
        canvas.height = Math.round(width / aspect);
        render();
      }
    }
    function enter(show: boolean) {
      visible = show;
      if (show) load();
      refresh();
    }
    function focus(id?: string) {
      if (!id) pointer = undefined;
      if (highlight !== id || !id) {
        highlight = id;
        render();
      }
    }
    function inspect(e: PointerEvent) {
      if (!canvas || !interactive) return;
      const r = canvas.getBoundingClientRect();
      pointer = [
        ((e.clientX - r.left) * WIDTH) / r.width,
        ((e.clientY - r.top) * heightOf(data, headline)) / r.height,
      ];
      if (story?.crop && !captioned(data, headline)) pointer[1] += story.crop;
      if ('parts' in data) focus(pick(data, ...pointer));
      else if (clock.current !== undefined || motion.matches) render();
      if (e.pointerType === 'touch') {
        clearTimeout(clearTimer);
        clearTimer = window.setTimeout(() => focus(), 1500);
      }
    }
    const leave = (e: PointerEvent) => {
      if (e.pointerType !== 'touch') focus();
    };
    const io =
      typeof IntersectionObserver !== 'undefined'
        ? new IntersectionObserver(([entry]) => enter(entry.isIntersecting))
        : undefined;
    const ro = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(resize) : undefined;
    const themeObserver = new MutationObserver(restyle);
    themeObserver.observe(root, { attributes: true, attributeFilter: ['data-theme'] });
    // Labels drawn before the page font arrived are drawn again.
    document.fonts?.ready.then(render);
    if (io) io.observe(canvas);
    else enter(true);
    ro?.observe(canvas);
    window.addEventListener('resize', resize);
    document.addEventListener('visibilitychange', refresh);
    motion.addEventListener('change', refresh);
    scheme.addEventListener('change', restyle);
    canvas.addEventListener('pointermove', inspect);
    canvas.addEventListener('pointerdown', inspect);
    canvas.addEventListener('pointerleave', leave);
    return () => {
      cancelled = true;
      pin.current = () => {};
      jump.current = () => {};
      cancelAnimationFrame(frame);
      clearTimeout(clearTimer);
      io?.disconnect();
      ro?.disconnect();
      themeObserver.disconnect();
      window.removeEventListener('resize', resize);
      document.removeEventListener('visibilitychange', refresh);
      motion.removeEventListener('change', refresh);
      scheme.removeEventListener('change', restyle);
      canvas.removeEventListener('pointermove', inspect);
      canvas.removeEventListener('pointerdown', inspect);
      canvas.removeEventListener('pointerleave', leave);
    };
  }, [data, headline, images, theme, interactive]);
  const description = label ?? data.description;
  const picture = (
    <>
      <canvas
        ref={element}
        className={parts ? undefined : className}
        role="img"
        aria-label={description}
        style={{
          width: '100%',
          height: 'auto',
          aspectRatio: String(shape(data, headline)),
          display: failed ? 'none' : 'block',
          ...(parts ? undefined : style),
        }}
      >
        {description}
      </canvas>
      {failed && <p>{description}</p>}
    </>
  );
  if (!parts) return picture;
  return (
    <div className={className} style={style}>
      {picture}
      <div ref={list} role="group" aria-label={'Parts of the story: ' + data.title} style={CHAPTERS}>
        {parts.map(({ name, note, at }) => (
          <button
            key={name}
            type="button"
            style={CHAPTER}
            onClick={() => (time === undefined ? jump.current(at) : onSeek?.(at))}
          >
            <span aria-hidden="true" style={TRACK}>
              <span style={FILL} />
            </span>
            <span style={{ display: 'block', fontWeight: 600 }}>{name}</span>
            <span style={{ display: 'block', opacity: 0.72 }}>{note}</span>
          </button>
        ))}
      </div>
    </div>
  );
}
