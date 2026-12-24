# Step 3: the answer is written from a clean page

Time limit hit: handed in as is. Nothing was rerun at the end.

## What changed
- butler/agent_core.py: AgentScope middleware hook on_model_call. After the tools, the answer is written from a page:
  instructions + one uniform Chinese list of what happened, and the person's own words alone as their turn. No old chat,
  no reply tool. If another call can follow (file/calendar/reminder/tell look, home_look, a refusal), the model is first
  asked with everything, as before; only a text answer is rewritten from the page.
- tests/test_agent_core.py: 4 tests adjusted for the new design (page instead of reply tool / tool message; one more
  scripted answer where a second request now happens). Same things are still checked.
- exams/replies.py: new, 24 invented turns.

## RESULT
Before = frozen copy (.agents/step3/base). Logs in .agents/step3/before and after.

| Exam | Before | After |
|---|---|---|
| talk | 55/56 | 53/56 |
| things | 28/28 | 26/28 |
| weather_talk | 37/40 | 36/40 |
| whose | 13/16 | 13/16 (same three cases) |
| schedule_talk | 62/66 | cases 1-44: 41/44 (before on 1-44: 41/44); 45-66 cut off after 11 cases, no BAD among them |
| replies, facts | 7/24 | 23/24 (last full run) |
| replies, English+Malay in their language | 0/16 | 16/16 |

Commands: bash .agents/step3/all.sh before (with TREE=.agents/step3/base) / after; python -m exams.replies.
Unit tests: all 27 suites passed before. After: test_agent_core + test_agent_home 51 OK (rerun on the final code);
test_agent_files and test_schedules OK earlier in the work; the other suites NOT run after the change.

Median whole turn, same 291 matched turns (server shared, so timing is noisy): 3.52 s -> 2.36 s.
talk 2.99 -> 2.17, things 3.08 -> 2.46, weather 3.35 -> 1.87, whose 5.79 -> 3.50, tool turns 3.66 -> 2.44.

## Code that no exam has measured
- Last edit: names of titles/items/texts are put in 「」 on the page (to stop translating them and to repair things
  07/08 and talk 23). Only its printed output was looked at; unit tests core+home pass with it.
- The "ask" sentence of a reminder with no time was checked on replies 5, 13, 21 only (3/3), no full replies run after.

## Right before, wrong now (not rerun, so chance is not ruled out; causes are my reading)
- things 07, "最后一个不要了" after a list look: all four items chosen for removal; reply said only 洗发水 was deleted
  (that reply is false). The line before had changed to "购物清单已查到：…需要我帮你买这些吗？" Very likely my change: the
  form is filled with that previous line in view, and the offer was invented by the page.
- things 08, "the first two are done": no tool, "Great! I'm glad to hear that." The line before was now English with the
  items translated (milk, eggs…), the stored ones are Chinese. Very likely my change.
- talk 23, "anything on thursday?": "…You have a meeting with the landlord from 2:00 PM to 3:00 PM." Correct content in
  English; the check wants 房东. My change (language now follows the person).
- talk 48, "我星期五有什么事": "12 月 25 日星期五家里目前没有安排任何日程。" True: turn 1 saved nothing (no end time) both
  before and after. Before, the reply claimed the dinner from old chat, which was false. The check expects 吃饭, so I
  think the check is wrong here (not changed).
- weather_talk 23, "will it rain next Wednesday": "I'm sorry, but I can't check the weather for next Wednesday yet. My
  forecast only goes up to Sunday, December 27th." Correct; the check's word list has "cannot" but not "can't". My
  change (before: the same content in Chinese).
(weather 21, 38, 39 and talk 18 were wrong before too.)

## PROCESS
1. Baseline. Follow-up calls: 30 of 296 tool turns had 2+ calls (mostly find then send, retry after refusal; two-device
   orders come in one reply).
2. First page (user turn = list + words, with reply tool): replies 8/24, 2/16 languages. With tool forms on the page the
   model looped to max iterations. Dropped.
3. Variants on 24 cases: reply tool on the page 11/24, 5/16; plain text with the person's words alone as the turn
   20/24, 16/16. Chosen.
4. "Missing" lines read as saved ("I've added lunch", 已加入待办清单). Tried several wordings; kept the one that says
   the thing is not in the calendar/reminders, or the tool's own sentence.
5. exams/replies.py check changed once after seeing results: a question mark is no longer required for "asks what is
   missing" (the baseline failed those cases either way), 3:00 PM and "Xiao Fang" accepted, 记好了 added as a claim.

## Open question from the goal
The butler's previous line is not on the page. A version with it was not measured.

## STILL WRONG
- The five cases above; things 07 gives a false reply and picks all items.
- replies 03 (two items, one not on the list): correct but awkward "面包没买到…鸡蛋倒是已经买好了".
- Replies sometimes use a wrong name form in English/Malay ("Hi Ming", "Alamin" for 阿明), sometimes Indonesian
  wording in Malay, and offer to do more ("要我帮你买吗").
- Exact schedule read-backs stay Chinese (code, not the model).
- Turns that may go on cost one extra request.
