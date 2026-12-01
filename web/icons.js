// Shared outline icons, sized by their owning control.
const shapes = {
  spark: '<path d="M12 3c.9 4.8 2.9 6.9 7.7 8-4.8 1-6.8 3.1-7.7 8-.9-4.9-3-7-7.8-8 4.8-1.1 6.9-3.2 7.8-8Z"/><path d="M20 2v4m-2-2h4"/>',
  chats: '<path d="M16 12.4A6.4 6.4 0 0 0 17 9c0-3.5-3.4-6.2-7.4-6.2S2 5.5 2 9c0 1.8.9 3.4 2.5 4.5l-.7 2.7 3.2-1.4c.8.2 1.6.4 2.5.4"/><path d="M21.9 14.3c0 1.6-.8 3-2.1 4l.5 2.3-2.8-1.2a8 8 0 0 1-2 .3c-3.5 0-6.3-2.4-6.3-5.4s2.8-5.4 6.3-5.4 6.4 2.4 6.4 5.4Z"/>',
  search: '<circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 4.8 4.8"/>',
  down: '<path d="m6 9 6 6 6-6"/>',
  right: '<path d="m9 5 7 7-7 7"/>',
  back: '<path d="m14.5 4.5-7.5 7.5 7.5 7.5"/>',
  account: '<rect x="3" y="5" width="18" height="14" rx="3"/><circle cx="9" cy="10.5" r="1.6"/><path d="M6 15.5c.7-2.6 5.2-2.6 6 0M15 10h3m-3 4h2"/>',
  check: '<path d="m4 12 5 5L20 6"/>',
  checks: '<path d="m2 12 4 4 9-10m-4 8 2 2 9-10"/>',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  close: '<path d="m6 6 12 12m0-12L6 18"/>',
  smile: '<circle cx="12" cy="12" r="9"/><path d="M8 14.2c1.8 3 6.2 3 8 0"/><circle cx="9" cy="10" r=".7" fill="currentColor"/><circle cx="15" cy="10" r=".7" fill="currentColor"/>',
  reply: '<path d="M5.4 4.7h13.2A2.4 2.4 0 0 1 21 7v8.5a2.4 2.4 0 0 1-2.4 2.4h-8.3l-5 3.1v-3.1A2.4 2.4 0 0 1 3 15.5V7a2.4 2.4 0 0 1 2.4-2.3Z"/><path d="M7 9h10M7 13h6"/>',
  send: '<path d="m3 10 18-7-6.3 18-3.9-7.7L3 10Z"/><path d="m10.8 13.3 6.5-6.4"/>',
  photo: '<rect x="3" y="4" width="18" height="16" rx="3"/><circle cx="8.3" cy="9.2" r="1.4"/><path d="m5.5 17 4.5-4.8 2.6 2.6 3.1-3.5 3.3 3.5"/>',
  expand: '<path d="M14.5 4H20v5.5m-5.5 0L20 4M9.5 20H4v-5.5m0 5.5 5.5-5.5"/>',
  users: '<circle cx="9" cy="8" r="3"/><path d="M3 19v-1a6 6 0 0 1 12 0v1m1-13a3 3 0 0 1 0 6m1.5 2a5 5 0 0 1 3.5 5"/>',
  inbox: '<path d="m3 14 3.3-9h11.4l3.3 9v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/><path d="M3 14h5l2 3h4l2-3h5"/>',
  clipboard: '<rect x="5" y="5" width="14" height="16" rx="2"/><rect x="9" y="3" width="6" height="4" rx="1"/><path d="M9 12h6m-6 4h4"/>',
  chart: '<path d="M4 19h16M6 14l4-4 3 3 6-7m-5 0h5v5"/>',
};
export function icon(name, size = 18) {
  return `<svg class="icon" aria-hidden="true" width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round">${shapes[name]}</svg>`;
}
