# LSG dashboard design brief

- **Product:** live view of one Linux machine's heat, memory, disks, GPU use and kernel safety settings, for the person who owns it. Platform: GNOME/Linux desktop, GTK 4 with libadwaita 1.5. Type: tool.
- **Primary task per screen:** Overview: is anything wrong? Hardware: which part? Processes: which program, now or in the past? Protection: are the safety settings intact? Workloads: what can free GPU memory? Recovery: did the last session end cleanly? Event History: what happened? Settings: change limits.
- **Direction:** a quiet instrument panel that looks like the desktop's own apps. Normal readings are plain text and grey lines; colour appears only where a limit is passed. Each fact is on screen once.
- **Colour:** none of our own. Everything comes from the desktop theme: text colour at lower strength for charts, `warning` and `error` for problems, the accent for selection, switches and the one main button. Light, dark, high contrast and custom themes follow by themselves.
- **Status:** no pills, badges, tags or dots. A normal state is plain words. A problem is a small icon plus coloured words at normal text size (triangle for warning, octagon for critical), said once, next to the thing it is about. In the table of cores, where an icon on every line would be noise, the number is bold instead.
- **Numbers:** the precision a person acts on (57 °C, 51%, 9.0 GiB), tabular figures, each limited reading drawn against its limits.
- **Charts:** one measure per chart, on real clock time, straight lines between real readings, gaps left as gaps. No smoothing, gradients, legends or movement.
- **Type:** the system font with libadwaita's text styles; monospace only for commands and paths.
- **Layout:** sidebar plus one page. Lists are boxed lists, large tables are sortable column views, details open in a side pane only when something is selected. Text columns stay readable on a wide screen; below 720 sp the sidebar becomes its own page, less important table columns leave first and details open over the table. Usable from 360 px and at 200% text.
- **Words:** what happened, not log lines ("GPU woke for 20 s", never `D3cold`). Boot IDs, `/proc` paths and metric names stay in tooltips or details. GNOME capitals: Header Case for titles and buttons, sentences elsewhere.
- **States:** every list says whether it is loading, empty, failed (why, and Try Again) or offline. A list never shows zero while it is still loading.
- **Actions:** one main button per page. Blocked actions say why. Kill asks first.
- **Defaults rejected:** our own dark palette with a crimson accent, because it clashed with the desktop's theme and made the accent look like an error; a status bar and Refresh button, because the page is live; metric cards with sparklines, because they hide the limits.
