# LSG dashboard design brief

- **Product:** live view of one Linux machine's heat, memory, GPU work and kernel safety settings. Audience: the machine's owner. Platform: Linux desktop, GTK 4. Type: tool.
- **Primary task per screen:** Overview: is anything wrong? Hardware: which sensor or core? Inspector: which live or past process? Protection: are kernel safety and services intact? Workloads: free GPU memory safely. Recovery: was the last shutdown clean? Event History: what happened? Settings: change limits.
- **Palette:** `src/lsg/ui/palette.py` defines semantic roles in `DARK` and `HIGH_CONTRAST`, emitted as `@define-color lsg_*` for `default.css` (and user `~/.config/lsg/lsg.css`) and `rgb()` for Cairo. Surfaces stay dark; crimson marks the active page, primary action, selection and focus.
- **Type:** system font for all text, with tabular figures on numbers; `monospace` only for paths, command lines and boot IDs. All CSS sizes stay in `rem` and scale with system text.
- **Status:** OK is silent. Only warning or critical states show coloured tags, dots or numbers alongside words; unknown values show as muted `—`. Counts beside headings are plain muted text.
- **Charts:** hues identify the subject—CPU blue, GPU violet, memory teal—with a second measure dashed and legend swatches matching their line. Bars stay neutral unless past a configured limit.
- **Surfaces:** sections sit directly on the window background with thin lines between rows. Boxes are used only for chart plot areas, Settings groups, the Inspector detail pane and notices—never a box inside a box, and no thick decorative borders.
- **Motion:** bars, charts and stack transitions take at most 200 ms and snap immediately when `gtk-enable-animations` is off. Numeric readings update directly without rolling through unmeasured values.
- **High contrast:** switches live to `HIGH_CONTRAST` when GNOME `high-contrast` or a `HighContrast` GTK theme is set, keeping any user `lsg.css` overrides.
- **Words:** sentence case, plain Linux terms without code identifiers, kernel and procfs paths in tooltips, no `·` chains, verb + object buttons, and clear guidance when offline or empty.
- **Layout & shortcuts:** columns drop and rows wrap down to 437 px width, the sidebar collapses to an icon rail, and window size is remembered. Every control has an accessible name and focus ring; `Alt+1..8`, `Ctrl+R/F/,/?/W/Q`, `F1/F5`, `Menu`/`Shift+F10` and right-click process menus (without Stop/Kill) drive it from the keyboard.
- **Actions:** config-blocked actions are disabled with reasons on the page; Kill confirms first.
- **Default rejected:** one fixed wide layout, because a 1920 px screen at 150% scaling has only 1280 px.
