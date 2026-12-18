# Discord meeting bot

Joins a Discord voice channel and writes down what each person says, with their name, in a thread.
Made for Burmese conversations with some English and Japanese.

- Separate text for each speaker
- A new thread for every recording, with the times people join and leave
- Saves each recording as text, ready for another program to read or summarize
- Leaves by itself when the voice channel is empty

The bot does not recognize speech itself. It sends each sentence to a speech-to-text server on the same PC,
which is **not included here** (see [Speech-to-text server](#speech-to-text-server)).

## Set up

Made for Windows. Needs [uv](https://docs.astral.sh/uv/).

1. Create a bot in the [Discord Developer Portal](https://discord.com/developers/applications). Invite it with the
   scopes `bot` and `applications.commands`, and the permissions View Channels, Send Messages,
   Create Public Threads, Send Messages in Threads and Connect.
2. Install:

   ```powershell
   uv venv --python 3.11
   uv pip install -r requirements.txt
   copy .env.example .env
   ```

3. Put the bot token and the key for your speech-to-text server in `.env`. Never share that file.
4. Start the speech-to-text server, then `start-bot.bat`.

## Use

- `/record-start`: the bot joins your voice channel and starts a thread.
- `/record-stop`: the bot stops and leaves. It also leaves 10 seconds after the last person does.

Each recording is saved in `sessions/<id>/`. Audio is not saved.

- `session.json`: status (`recording`, `finished` or `interrupted`), times and speakers
- `transcript.txt`: `[time] name (language): text`

**Recording people may need their consent where you live.** The bot posts a notice in the text channel when it
starts. Tell everyone in the call as well.

## Speech-to-text server

The bot sends every sentence to this address (`API` in `bot.py`):

```
POST http://127.0.0.1:7860/stt?src=auto&tgt=
Authorization: Bearer <MYANMAR_API_KEY>
Body: WAV, 16 kHz, mono, 16-bit
```

It expects JSON back. `lang` is `mya`, `eng` or `jpn`. An empty `text` means nothing was said.

```json
{"text": "Can you hear me?", "lang": "eng"}
```

## Known limits

- The first second or so of a speaker's audio can be lost while the bot connects.
- Keep `davey` at 0.1.7: discord.py 2.7.1 cannot decrypt voice with davey 0.2 or newer.
