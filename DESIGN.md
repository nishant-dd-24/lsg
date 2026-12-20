# LSG dashboard design brief

- **Product:** live view of one Linux machine's heat, memory, GPU work and kernel safety settings. Audience: the machine's owner. Platform: Linux desktop, GTK 4. Type: tool.
- **Primary task per screen:** Overview: is anything wrong? Hardware: which sensor? Inspector: which process? Workloads: free GPU memory safely. Events: what happened? Settings: change limits.
- **Direction:** "Crimson Nocturne": dark blue-black panels, one crimson accent, dense readings in monospace.
- **Type:** Inter for interface text, JetBrainsMono Nerd Font for readings. Sizes are in `rem`, so they follow the system font size and text scaling. Steps: 0.77, 0.85, 0.92, 1, 1.23, 2.
- **Colour:** crimson is the accent. Green, amber and red mean OK, warning and critical, always with text. Grey means no reading. A chart legend dot always matches the colour of its line.
- **Status:** a headline names the worst current problem. It is never green while a reading is past a limit.
- **Layout:** columns drop and rows wrap as the window narrows; the sidebar becomes icons. A long value shortens or wraps and never widens the window.
- **Actions:** an action that config forbids is disabled with the reason on the page. Killing a process asks first. Tags are never styled like buttons.
- **Copy:** plain words, verb first.
- **Default rejected:** one fixed wide layout, because a 1920 px screen at 150% scaling has only 1280 px.
