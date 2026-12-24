# Chat-Suche (In-Chat Search) – Design

**Datum:** 2026-12-23  
**Umfang:** Kleine Änderung (Frontend-Feature, keine Backend-Änderungen)

## Ziel & Warum
Nutzer sollen alte Stellen innerhalb der aktuell geöffneten Chat-Konversation schnell wiederfinden können, ohne dass die normale Chat-Oberfläche dauerhaft überladen wirkt.

## Ziele, Nicht-Ziele & Anti-Ziele
- **Ziele:**
  - Im Normalzustand unsichtbar; wird über einen kleinen Lupen-Button im Header geöffnet/geschlossen.
  - Suche unabhängig von Groß-/Kleinschreibung über den gesamten Verlauf der aktiven Session (auch in noch nicht gerenderten älteren Nachrichten).
  - Treffer direkt im sichtbaren Nachrichtentext hervorheben (`<mark>`), aktiver Treffer optisch stärker hervorgehoben, inkl. Trefferzähler (`aktuell / gesamt`).
  - Navigation per klickbaren `▲`-/`▼`-Buttons sowie Tastatur im Suchfeld (`Pfeil hoch`/`Pfeil runter`, `Enter`, `Shift+Enter`, `Esc` zum Schließen), startend beim neuesten Treffer mit Rundlauf.
  - Voll funktionsfähig auf Desktop und Smartphone.
- **Nicht-Ziele:**
  - **Kein** Abfangen von `Strg+F` / `Cmd+F` (Browser-Suche bleibt unverändert).
  - Keine chatübergreifende Suche über alle Sessions.
  - Kein Backend-Such-Endpoint.
  - Keine Regex- oder komplexe Filtersyntax.
  - Keine Suche innerhalb eingeklappter KI-Gedankengänge (`<details class="ai-reasoning">`).
- **Anti-Ziele:**
  - Kein Ruckeln auf Smartphones bei sehr langen Chats durch vorschnelles Rendern aller älteren Nachrichten beim ersten Tastendruck.
  - Keine Beschädigung von gerendertem Markdown, Links, Download-Buttons oder Warteschlangen-Elementen beim Setzen/Entfernen von Markierungen.
  - Keine zurückbleibenden Markierungen oder offenen Suchzustände nach einem Chat-Wechsel oder Logout.

## Rahmenbedingungen
- Vanilla ES6 Frontend in `app/static/` ohne neue Abhängigkeiten oder Build-Schritt.
- Muss nahtlos mit dem progressiven Nachladen in `chat_view.js` (`state.currentSessionHistory`, `state.currentRenderStartIndex`, `MESSAGE_BATCH_SIZE = 20`) sowie mit SSE-Streaming und Session-Wechseln zusammenarbeiten.

## Betrachtete Ansätze
1. **Option 1: Vorab-Suche im Speicher + On-Demand-Nachrendern + DOM-Textknoten-Highlighting (Gewählt)**
   - Durchsucht `state.currentSessionHistory` (ohne `<thought>`/`<thinking>`/`<gedanken>`-Blöcke) im Speicher und rendert ältere Batches erst bei Bedarf bis zur angesprungenen Zielnachricht ins DOM. Markiert Treffer in gerenderten Nachrichten per DOM-`TreeWalker` mit `<mark>`.
   - *Abwägung:* Bewahrt die schnelle Performance bei langen Chats (insb. mobil), gegen etwas mehr Zustandslogik für noch nicht gerenderte Treffer.
   - *Warum gewählt:* Vom Benutzer gewählt, da RememberBot das schrittweise Rendern gezielt für lange Chats nutzt.
2. **Option 2: Komplette Session bei Suchstart rendern + reine DOM-Suche (Verworfen)**
   - Rendert bei Sucheingabe einmalig alle Nachrichten ins DOM und sucht danach rein im DOM.
   - *Abwägung:* Einfacherer Code und exakte Deckungsgleichheit mit dem DOM, aber potenziell spürbare Verzögerung auf Mobilgeräten bei sehr langen Verläufen.
3. **Option 3: Backend-Such-API (Ausgeschlossen)**
   - Verworfen, da `GET /api/sessions/{id}/history` bereits den kompletten Verlauf der aktiven Session in den Browser lädt.

## Festgelegtes Verhalten & UI

```text
Normalzustand (Header):
[☰] [🤖 Chat-Titel]               [U] [🔍] [⚙] [⎋]

Geöffnete Suche (schmale Leiste direkt unter dem Header):
[ Suchbegriff...              ]  2 / 5  [▲] [▼] [✕]
```

- **Auslöser (vom Benutzer vorgegeben):** Kleiner Lupen-Button (`ph-magnifying-glass`) im Header neben den Chat-Einstellungen; deaktiviert, solange keine Session aktiv ist. Kein `Strg+F`/`Cmd+F`.
- **Suchleiste (abgestimmter Vorschlag):** Schmale Leiste direkt unter `.app-header` (volle Breite auf Mobilgeräten, damit der Chat-Titel nicht abgeschnitten wird) mit Eingabefeld, Trefferzähler (`2 / 5` bzw. `0 / 0`), `▲` (älter), `▼` (neuer) und `✕` (Schließen).
- **Navigation (abgestimmter Vorschlag):**
  - Startet beim neuesten Treffer (chronologisch letzter Treffer).
  - `▲` / `ArrowUp` / `Shift+Enter`: vorheriger (älterer) Treffer, mit Rundlauf vom ältesten zum neuesten.
  - `▼` / `ArrowDown` / `Enter`: nächster (neuerer) Treffer, mit Rundlauf vom neuesten zum ältesten.
  - `Esc` oder erneuter Klick auf Lupe/`✕`: schließt die Suche und entfernt alle `<mark>`-Elemente rückstandsfrei (`normalize()`).
- **On-Demand-Nachrendern & Highlighting (technische Umsetzung):**
  - Gerenderte `.message`-Elemente erhalten `data-history-index` (Index in `state.currentSessionHistory`), sodass Treffer eindeutig zugeordnet werden können.
  - Beim Sprung auf einen Treffer mit `historyIndex < state.currentRenderStartIndex` rendert ein Hilfsaufruf in `chat_view.js` (`renderMessagesUpTo(historyIndex)`) die dazwischenliegenden älteren Nachrichten ins DOM und aktualisiert `state.currentRenderStartIndex`.
  - Ein sicherer DOM-`TreeWalker` markiert Textknoten innerhalb von `.message-bubble .markdown-body` (unter Ausschluss von `details.ai-reasoning` und `.download-links-container`) mit `<mark class="search-highlight">` bzw. `.active` für den aktuellen Treffer und scrollt ihn mittig in den sichtbaren Bereich (`scrollIntoView({ behavior: 'smooth', block: 'center' })`).
- **Lebenszyklus-Randfälle (unsere Festlegung):**
  - Bei Session-Wechsel, Session-Löschung oder Logout wird die Suchleiste geschlossen und der Suchzustand zurückgesetzt.
  - Werden bei aktiver Suche durch Hochscrollen weitere ältere Nachrichten nachgerendert, erhalten auch diese direkt ihre Such-Markierungen.
  - Laufende Streaming-Nachrichten (`.message.streaming`) werden während des Streamings nicht durch DOM-Highlighting manipuliert.

## Offen für die Implementierung
- Konkrete CSS-Farben/Abstände passend zum bestehenden Slate-/Emerald-Theme in `app/static/styles.css`.
- Feintuning von Eingabe-Debounce (z. B. ~150 ms) und der leichten Markdown-Bereinigung für die Vorab-Trefferzählung in ungerenderten Nachrichten.
- End-to-End-Tests mit Playwright in `tests/e2e/test_chat_search_e2e.py` (Öffnen/Schließen, Trefferzählung, Pfeil hoch/runter inkl. Rundlauf, Nachrendern älterer Nachrichten > 20, Ausschluss von KI-Gedankengängen, Reset bei Chat-Wechsel, kein Abfangen von `Strg+F`).
