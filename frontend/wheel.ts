// A scroll wheel of suggested prompts, like a rhythm game's level select: the prompts sit on a curved arc
// but the text always faces the user, so it stays easy to read. Scroll, drag or use the arrow keys to spin it. The prompt in the middle is selected: click it (or press Enter) to send it; clicking
// any other prompt spins the wheel to it first.
const ROW = 38;               // px between prompts
const STEP = 0.36;            // radians between prompts around the wheel
const RADIUS = ROW / STEP;    // so neighbouring prompts sit about ROW apart
const CURVE = 0.55;           // how far prompts curve to the right as they move away from the middle
const WHEEL_STEP_PX = 16;     // trackpad scroll distance per prompt
const DRAG_STEP_PX = 24;      // drag distance per prompt
const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');

export class Wheel {
  disabled = false;
  private items: HTMLElement[] = [];
  private texts: string[] = [];
  private pos = 0;            // the (fractional) index currently drawn in the middle
  private target = 0;         // the index the wheel is spinning towards
  private frame = 0;
  private scrolled = 0;
  private drag: {y: number; start: number; moved: boolean} | null = null;
  private dragged = false;

  constructor(private root: HTMLElement, private onPick: (text: string) => void) {
    root.tabIndex = 0;
    root.setAttribute('role', 'listbox');
    root.addEventListener('wheel', e => this.onWheel(e), {passive: false});
    root.addEventListener('pointerdown', e => this.onPointerDown(e));
    root.addEventListener('keydown', e => this.onKey(e));
    window.addEventListener('pointermove', e => this.onPointerMove(e));
    window.addEventListener('pointerup', () => this.onPointerUp());
  }

  set(texts: string[]) {
    this.texts = texts;
    this.items = texts.map((text, i) => {
      const item = document.createElement('div');
      item.className = 'wheel-item';
      item.id = 'wheel-' + i;
      item.setAttribute('role', 'option');
      const label = document.createElement('span');
      label.className = 'wheel-label';
      label.textContent = text;
      item.append(label);
      item.onclick = () => this.onClick(i);
      return item;
    });
    this.root.replaceChildren(...this.items);
    this.pos = this.target = Math.floor((texts.length - 1) / 2);  // start in the middle so both sides are full
    this.render();
  }

  private clamp(i: number) { return Math.max(0, Math.min(this.items.length - 1, i)); }
  private get selected() { return Math.round(this.target); }

  private go(i: number) {
    this.target = this.clamp(i);
    this.animate();
  }
  private animate() {
    if (reducedMotion.matches) { this.pos = this.target; this.render(); return; }
    if (this.frame) return;
    const tick = () => {
      this.pos += (this.target - this.pos) * 0.2;
      if (Math.abs(this.target - this.pos) < 0.002) this.pos = this.target;
      this.render();
      this.frame = this.pos === this.target ? 0 : requestAnimationFrame(tick);
    };
    this.frame = requestAnimationFrame(tick);
  }

  private render() {
    const selected = this.selected;
    this.items.forEach((item, i) => {
      const angle = (i - this.pos) * STEP;
      const hidden = Math.abs(angle) > 1.45;  // past the top or bottom of the wheel
      item.style.visibility = hidden ? 'hidden' : '';
      const far = Math.min(Math.abs(i - this.pos), 4);
      // flat text on a curved path: up/down around the wheel, drifting right and shrinking a little with distance
      item.style.transform = `translate(${(1 - Math.cos(angle)) * RADIUS * CURVE}px, ${Math.sin(angle) * RADIUS}px) scale(${1 - far * 0.05})`;
      item.style.opacity = String(Math.max(0.35, 1 - far * 0.18));
      item.classList.toggle('selected', i === selected);
      item.setAttribute('aria-selected', String(i === selected));
    });
    if (this.items.length) this.root.setAttribute('aria-activedescendant', 'wheel-' + selected);
  }

  private onClick(i: number) {
    if (this.dragged || this.disabled) return;
    if (i === this.selected) this.onPick(this.texts[i]);
    else this.go(i);
  }

  private onWheel(e: WheelEvent) {
    const dy = e.deltaMode === 1 ? e.deltaY * ROW : e.deltaY;  // some mice report lines, not pixels
    const dir = Math.sign(dy);
    if (!dir) return;
    // at either end, let the page scroll instead
    if ((dir < 0 && this.selected === 0) || (dir > 0 && this.selected === this.items.length - 1)) return;
    e.preventDefault();
    this.scrolled += dy;
    if (Math.abs(this.scrolled) >= WHEEL_STEP_PX) {  // a mouse notch (about 100px) moves one prompt
      this.scrolled = 0;
      this.go(this.selected + dir);
    }
  }

  private onPointerDown(e: PointerEvent) {
    if (e.button !== 0) return;
    this.drag = {y: e.clientY, start: this.target, moved: false};
    this.dragged = false;
  }
  private onPointerMove(e: PointerEvent) {
    if (!this.drag) return;
    const dy = e.clientY - this.drag.y;
    if (Math.abs(dy) > 5) this.drag.moved = true;
    if (!this.drag.moved) return;
    this.root.classList.add('dragging');
    this.target = this.clamp(this.drag.start - dy / DRAG_STEP_PX);
    this.animate();
  }
  private onPointerUp() {
    if (!this.drag) return;
    this.dragged = this.drag.moved;  // a drag shouldn't also count as a click on the prompt under the pointer
    this.drag = null;
    this.root.classList.remove('dragging');
    this.go(Math.round(this.target));
    setTimeout(() => { this.dragged = false; });
  }

  private onKey(e: KeyboardEvent) {
    const moves: Record<string, number> = {ArrowUp: -1, ArrowDown: 1};
    if (e.key in moves) this.go(this.selected + moves[e.key]);
    else if (e.key === 'Home') this.go(0);
    else if (e.key === 'End') this.go(this.items.length - 1);
    else if ((e.key === 'Enter' || e.key === ' ') && !this.disabled && this.items.length) this.onPick(this.texts[this.selected]);
    else return;
    e.preventDefault();
  }
}
