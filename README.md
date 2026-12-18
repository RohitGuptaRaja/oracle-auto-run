# Oracle ARM Capacity Poller — Safe Version (Mumbai + Hyderabad)

Dono Oracle account (Mumbai aur Hyderabad) me **2 OCPU / 12 GB** ka free ARM
server (VM.Standard.A1.Flex) banane ki try karta hai. Capacity na mile to
**har 2 minute** me dobara try karta hai, ek run me zyada se zyada 5.5 ghante
tak. Server bante hi **Telegram alert** aata hai.

## Telegram alert kab aayega

- 🎉 Server ban gaya (account ka naam ke saath — Mumbai ya Hyderabad)
- ✅ Server pehle se hai
- ⚠️ Asli error (auth/quota/limit) par poller ruk gaya
- ▶️ Manual run karne par "start ho gaya" wala test alert

Scheduled run me capacity na milne par koi alert nahi aayega, spam nahi hoga.

## Safe version me kya hai

- **Duplicate protection:** har attempt se pehle check karta hai ki A1 server
  pehle se to nahi hai. Hai to turant ruk jata hai, dusra nahi banata.
- **2 minute gap** har attempt ke beech. Rate limit (429) aaye to wait
  badhta jata hai (2 → 4 → 8 → max 10 minute).
- **Sirf capacity error par retry.** Auth/quota/limit jaisi asli galti aaye
  to turant ruk jata hai, Telegram alert bhejta hai aur workflow fail
  dikhata hai.
- **SSH key check:** `SSH_PUBLIC_KEY` khali ya galat format me hai to server
  banata hi nahi (warna login nahi hota).
- **Public subnet hi chunta hai**, private subnet utha kar fail nahi hota.
- **Log/alert me koi OCID, key ya bot token nahi chhapta** — Telegram fail
  ho jaye tab bhi nahi.
- Workflow ko repo me likhne ki permission nahi (`contents: read`), aur ek
  account par ek time par ek hi run chalta hai (concurrency lock).

## Setup

1. Is zip ki **andar wali files** apne GitHub repo ke root me daalo
   (`.github` folder repo ke root par hona chahiye).
2. Telegram par **@BotFather** se alert ke liye ek **alag naya bot** banao
   (OmniSave wala bot mat use karo — uska token kabhi revoke karna pade to
   alert band ho jayega). Bot ko ek baar `/start` message bhejo.
   Apni chat ID **@userinfobot** se pata kar lo.
3. **Har Oracle account ke liye apni nayi API key banao** (Mumbai aur
   Hyderabad dono me alag-alag). Astro ke paas jo API private keys hain wo
   chat me nahi bheji jayengi — tumhe apni key khud banani hai:
   Oracle Console → profile icon → **My profile → API keys → Add API key →
   Generate API key pair → Download private key → Add**. Uske baad jo
   **Configuration file preview** dikhe, wahi config hai.
   Private key file ko seedha GitHub secret me paste karo, chat me kabhi
   mat bhejna, aur download ki hui file sambhal kar rakho.
4. Repo **Settings → Secrets and variables → Actions** me ye secrets banao:
   - `MUMBAI_OCI_CONFIG` — Mumbai ke configuration file preview ka content
   - `MUMBAI_OCI_KEY` — Mumbai ki download ki hui API **private key** ka content
   - `HYDERABAD_OCI_CONFIG` — Hyderabad ke configuration file preview ka content
   - `HYDERABAD_OCI_KEY` — Hyderabad ki download ki hui API private key ka content
   - `SSH_PUBLIC_KEY` — tumhari SSH **public** key (ek line, `ssh-ed25519 ...`).
     Downloads me rakhi purani private key se Mac Terminal me public key
     nikal sakti hai: `ssh-keygen -y -f ~/Downloads/<private-key-file>`
   - `TELEGRAM_BOT_TOKEN` — naye alert bot ka token
   - `TELEGRAM_CHAT_ID` — tumhari Telegram chat ID
5. **Manual run se pehle Astro ko batao**, taaki wo purani 10-minute wali
   auto-apply dono account par pehle band kar de. Phir **Actions** tab me
   workflow ko ek baar manual run karo. Telegram par dono account ke
   "start ho gaya" alert aane chahiye — matlab sab sahi set hai. Dono
   system ek saath kabhi mat chalana, rate limit badhega.

Sirf ek account chalana hai to `.github/workflows/retry.yml` me dusre
account wala matrix block hata do.

## Dhyaan do

- **Private key aur bot token kabhi repo me commit mat karna**, sirf
  Secrets me daalna. Chat me bhi mat bhejna.
- **Private repo** me GitHub Actions ke free minutes bahut jaldi khatm
  honge (2 account × roz ~22 ghante runner). Public repo me standard runner
  free hai, lekin repo me write access sirf tumhare paas rakho — write
  access wala workflow badal kar secrets nikal sakta hai.
- GitHub wala pehla manual run karne se **pehle** Astro se purani
  10-minute wali auto-apply dono account par band karwana. Dono system ek
  saath chalenge to rate limit aur badhega.
- Server ban jaye to us account ka workflow band kar do: **Actions →
  workflow → ⋯ → Disable workflow**. Warna har 6 ghante run hota rahega aur
  "server pehle se hai" wala alert aata rahega.
- Public IP aur server Oracle Console ke instance page par milega.
