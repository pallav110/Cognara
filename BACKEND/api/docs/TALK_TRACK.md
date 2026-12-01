# TALK TRACK — Explaining Document Evidence to Vignesh

**What this is:** a script you can read off the screen while you walk him
through it. Every line is a *sentence you say out loud*. The code is there
so you can answer "where is that?" — not so he has to read it.

**The rule:** say one sentence, then let him click the next thing himself.
Do not explain the code. Show the behaviour, let him ask, then answer with
the file path.

---

## Before you start

Open these two tabs side by side:

- **Tab 1:** `http://localhost:30036/chat/37` (a chat with a document answer)
- **Tab 2:** your editor, with these files open in tabs:
  - `FRONTEND/dashboard/src/components/DocumentSourcesModal.jsx`
  - `FRONTEND/dashboard/src/components/DocumentPassageDrawer.jsx`
  - `BACKEND/api/backend/document_intelligence/answer.py`

---

## PART 1 — Show him the thing that works (10 min)

### 1. The one-sentence version

> "In this app, when you ask a question about a document, the answer comes
> with its *proof*. You're not just told something — you're told where it
> came from, and you can go look. Our job for databases is to make a
> database answer do the same thing."

Say it. Then stop talking. Let him ask what "proof" means. He will.

---

### 2. Show the answer

> "Look at my answer. See these little pills? `DeepLearning_Go… pp. 532–537`."

> "That's not decoration. That number is a link. It means: *this claim came
> from page 532 to 537 of that document.*"

> "And see this button? 'Sources 3'. Three pieces of evidence for this one
> answer."

---

### 3. Open the Sources

Click **Sources 3**.

> "This is the screen I actually care about. Look — for each source, it
> shows me the *actual sentence* the answer was built from. Not 'page 532',
> the words themselves."

> "So if the answer is wrong, I can see *why* it's wrong, right here, without
> leaving the chat."

**If he asks "where's that code?"** → `DocumentSourcesModal.jsx`, around
line 100. Say the filename; don't open it yet.

---

### 4. Open the passage — the good bit

Click **Open passage**.

> "Now watch this."

The panel slides in from the right. The page image appears, and there's a
**violet rectangle** on the words the answer quoted.

> "That purple box? That's the exact sentence. And the answer used *that
> sentence* to write what it wrote."

> "So the whole thing is: the model was given a paragraph, it wrote an
> answer, and we kept the paragraph and its position on the page. Now I can
> check the model's work with my own eyes."

**This is the moment.** Pause here. If you only get one thing across, get
this one.

**If he asks "where's that?"** → `DocumentPassageDrawer.jsx`. The highlight
is painted from `passages[].blocks[].bbox` — the coordinates stored during
OCR.

---

### 5. The reload

Hard-refresh the page.

> "Now refresh. Everything's still here. The evidence survives."

---

### 6. The three pieces

> "So an answer has three things attached to it:"

Point at each as you say it:

> "**One** — a label, so I know *which* source. `book.pdf p.12 l.3`."

> "**Two** — the actual text, so I can read the evidence without clicking."

> "**Three** — the position, so I can see it *in context*. Page number, and
> the box on the page."

---

## PART 2 — Show him the gap (5 min)

### 7. Now ask a database question

> "Now watch what happens when I ask the *database* the same kind of
> question."

Ask something like *"top 5 products by units sold"*.

The answer comes back as a table of numbers.

> "See? No pill. No 'Sources'. No rows. Just the numbers."

> "And I can't check *anything*. Where did 340 come from? Which table? Which
> column? Which rows? I have no idea. I have to trust it."

> "**That's the whole job.** Make the database answer look like the document
> answer."

Let that sit for a second.

---

### 8. What it becomes

> "Now — a database has no pages. There's no page 536 of a database. So
> here's what the proof becomes:"

Write this on the whiteboard / a sticky note, or just say it:

> "**The table, the columns, and the rows behind the number.**"

> "For 'top 5 products by units sold', the evidence is: the table
> `walmart_sales`, the columns `product_id` and `units_sold`, 5 rows, and
> the SQL that produced them."

> "So instead of a purple box on a page, you get a small table of rows. Same
> slot in the UI. Same 'Sources' button. Same check-my-work."

---

## PART 3 — Where to start (5 min)

### 9. The one place to start

> "You don't have to build all of it. There's one place to start."

Open `BACKEND/api/backend/nlsql/post_graph/executer.py`.

> "This function runs the SQL. Right here."

Scroll to the bottom of the function and point at **line 282**:

```python
return {"query_result": rows, "execution_error": None, "rows_count": len(rows)}
```

> "It already has the SQL. It already has the rows. So this is where we grab
> the evidence — we don't even run a second query, the rows are right there."

> "Your first task: make this return the table name, the columns, and the
> first few rows as well."

**The task, in one line:**

> "Make `executer_node` return the evidence alongside the rows."

> "One thing to watch: this function has **four** `return` statements that
> hand back rows — the normal one at 282, plus three others for the
> group/spice, file and proxy backends. All four need the evidence, or the
> answer will sometimes have it and sometimes not, depending on which
> backend served the query. That one's easy to miss."

---

### 10. The good news

> "And here's the good news — two things you might think you have to build
> already exist."

> "**One.** When the chat saves an answer, it already knows how to save
> evidence. Look at `persist_assistant_turn` — it already takes
> `citations`. The database path calls it, just doesn't pass anything. Look—"

Open `BACKEND/api/backend/services/agent_stages/nl_sql_pipeline.py` around
line 347.

> "See? It passes `sql_query` and `chart_data` but not `citations`. You add
> that one word and the saving is done."

> "**Two.** Finding which tables and columns the SQL touched. Don't write
> that yourself — it already exists in `sql_guardrails.py`."

Open `backend/services/sql_guardrails.py` and search `_extract_referenced_tables_ast`.

> "That. It's already parsing every SQL query we run. Just use it."

---

### 11. What NOT to build

> "Last thing. Things you might be tempted to do, that you should not:"

> "**Don't build a second Sources popup.** The existing one already works
> with any citation. A database citation just has no page number, and the
> popup already handles that."

> "**Don't reuse the PDF drawer for a table.** A database isn't a page."

> "**Don't write your own SQL parser.** Use the one in sql_guardrails."

> "**Don't turn off read-only** to make some query work. Read-only is
> enforced in four places on purpose."

---

## The whole thing in 30 seconds

If he only remembers one thing, make it this:

> "A document answer shows you the sentence it used, and where that sentence
> is on the page. A database answer should show you the rows it used, and
> which table they came from. Same 'Sources' button, same place in the UI.
> The code for saving it already exists — it's one keyword argument. The
> code for parsing the SQL already exists — use it. Start in
> `executer_node`."

---

## Cheat sheet

| If he asks | Answer |
|---|---|
| "Where does the Sources list live?" | `DocumentSourcesModal.jsx` |
| "Where's the purple highlight?" | `DocumentPassageDrawer.jsx` — from `passages[].blocks[].bbox` |
| "Where does the citation object come from?" | `answer.py`, `AnswerResult.citation_details` |
| "Where do I start?" | `nlsql/post_graph/executer.py`, `executer_node` |
| "How do I save the evidence?" | add `citations=` to the `persist_assistant_turn` call in `nl_sql_pipeline.py:347` |
| "How do I find the tables/columns?" | `_extract_referenced_tables_ast()` in `sql_guardrails.py:489` |
| "Can I reuse the popup?" | yes — `DocumentSourcesModal.jsx` already handles a citation with no page |
| "Is there a doc?" | `BACKEND/api/docs/DATABASE_PIPELINE_PARITY.md` |

---

## If he asks "why can't I just do X?"

| He says | You say |
|---|---|
| "Why not show the whole page for a database?" | A table is not a page. There's no image to show. The rows *are* the evidence. |
| "Why not just copy the document code?" | The UI code is reusable — the *evidence* is different. Page number becomes table name. Purple box becomes a row table. |
| "Can't I just show the SQL?" | The SQL alone doesn't prove the numbers. Show the rows the SQL returned. |
| "Isn't the source list enough?" | The source list for a document *has* the passage in it. A table name alone doesn't. Put the rows in. |
| "What about page numbers then?" | There aren't any. Leave the field null — the UI already handles a citation with no page. |
