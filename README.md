# Oracle Fusion HCM Assistant (free version)

A free, public web assistant for Oracle Fusion Cloud HCM questions. Anyone with the link can use it from any phone or computer. It runs on free hosting and free AI models, so your laptop can stay off and nothing costs money.

## How it stays free and keeps answering

- **Several free AI models.** It tries free models from Groq, Google Gemini and OpenRouter in turn. When one reaches its free limit or is down, it rests that model and moves to the next one automatically.
- **One AI request per question.** The server searches Oracle's documentation itself, without the AI, and passes the best excerpt to the model. That stretches the free allowance as far as possible.
- **No card on any account.** None of these services can charge you if you never add a payment method.
- **Conversations live in each visitor's browser.** Nothing is lost when the free server goes to sleep.

**Honest limits.** Free AI services cap how much you can use each day, and those caps change without notice. With all three keys added, expect very roughly a hundred or more questions a day across all visitors. The first visit after 15 quiet minutes takes up to a minute while the free server wakes up. If every model is resting, visitors see a friendly "try again in a few minutes" message with a **Try again** button.

---

## Setup, step by step (about 20 minutes, browser only)

You don't need to install anything on your computer.

### Step 1: Get free AI keys

Use your personal email for every account. **Don't add a payment card anywhere.**

**Groq (most important)**
1. Go to https://console.groq.com and sign up.
2. Open **API Keys**, click **Create API Key**, and copy it. It starts with `gsk_`.

**Google Gemini**
1. Go to https://aistudio.google.com and sign in with a personal Google account.
2. Click **Get API key**, then **Create API key**, and copy it.
3. Don't set up billing. Without billing you stay on the free tier.

**OpenRouter (backup)**
1. Go to https://openrouter.ai and sign up.
2. Open **Keys**, click **Create Key**, and copy it. It starts with `sk-or-`.
3. Don't buy credits.

Keep the three keys in a private note. You need at least one; all three give the most free answers.

### Step 2: Put the code on GitHub

1. Sign up at https://github.com with your personal email.
2. Click **+** (top right) and choose **New repository**. Name it `oracle-hcm-assistant`, choose **Public** or **Private** (either works), and click **Create repository**.
3. Click **uploading an existing file**.
4. Unzip `oracle-hcm-assistant-free.zip`. Open the `oracle-hcm-assistant` folder, select **everything inside it**, and drag it onto the GitHub page.
5. Click **Commit changes**.

There are no keys in these files, so they're safe to upload.

### Step 3: Put it online with Render

1. Go to https://render.com and sign up with **GitHub**.
2. Click **New +** and choose **Web Service**. Pick your `oracle-hcm-assistant` repository.
3. Fill in:

   | Setting | Value |
   |---|---|
   | Language | Python 3 |
   | Build Command | `pip install -r requirements.txt` |
   | Start Command | `uvicorn app:app --host 0.0.0.0 --port $PORT` |
   | Instance Type | **Free** |

4. Under **Environment Variables**, add the keys you have:

   | Key | Value |
   |---|---|
   | `GROQ_API_KEY` | your Groq key |
   | `GEMINI_API_KEY` | your Gemini key |
   | `OPENROUTER_API_KEY` | your OpenRouter key |

5. Click **Create Web Service** and wait a few minutes until it says **Live**.

### Step 4: Share it

Open the link at the top of the Render page, for example `https://oracle-hcm-assistant.onrender.com`. Ask a question to check it works, then share the link with anyone.

To see which free models are working right now, open `<your link>/api/status`.

---

## Settings (Render > your service > Environment)

| Setting | Default | What it does |
|---|---|---|
| `QUESTIONS_PER_HOUR` | `40` | Questions one visitor can ask per hour, so one person (or a bot) can't use up everyone's free allowance. Set `0` for no limit. |
| `ACCESS_KEY` | empty | Empty means anyone with the link can use it. Set a password to restrict it; visitors enter it once. |
| `MODEL_CHAIN` | Groq, Gemini, OpenRouter models | Which free models to try, in order, as `provider:model` separated by commas. |
| `DOC_SEARCH` | `on` | Set `off` to skip the Oracle documentation search. |
| `MAX_ANSWER_TOKENS` | `2500` | Longest answer allowed. Smaller answers save free allowance. |

**If a model is retired.** Free providers rename and retire models often. If `/api/status` shows a model with a "key or model problem", copy a current model name from that provider's console (for example Groq's **Models** page) and update `MODEL_CHAIN`. The other models keep answering in the meantime.

## Personal notes (optional)

Put your own Fusion HCM learning notes in `knowledge/` as `.md` or `.txt` files and upload them to GitHub. When a question matches, the assistant uses them. Never put employer documents or personal data there.

## Files

| File | Purpose |
|---|---|
| `app.py` | The web server: chat page, `/api/ask`, `/api/status` |
| `llm.py` | Free AI models with automatic fallback |
| `research.py` | Free Oracle documentation search and your notes |
| `system_prompt.md` | The assistant's Fusion HCM expertise and rules. Edit to change its behavior. |
| `static/index.html` | The chat page |

## Run it on your own computer (optional)

```bash
python -m venv .venv
.venv\Scripts\activate          # Mac/Linux: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env          # Mac/Linux: cp .env.example .env
# add your keys to .env
uvicorn app:app --port 8000
```

Then open http://localhost:8000.

## Good to know

- Free models are good but weaker than paid ones. They can be wrong about exact navigation paths or HDL attribute names, so check important details against Oracle's documentation and test in a non-production environment first.
- Free AI services may use what's sent to them to improve their products. Never enter employer data or anyone's personal details.
