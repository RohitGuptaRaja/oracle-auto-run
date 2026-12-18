# Oracle Stack Apply Poller — GitHub Actions

GitHub ke server se tumhare **pehle se bane hue Oracle stack** par baar-baar
**Apply** karwata hai, jab tak capacity milkar server na ban jaye.

Ye direct naya server nahi banata — stack me jo setting pehle se hai
(2 OCPU / 12 GB, SSH key, subnet) wahi use hoti hai. Isiliye **SSH key ka
koi secret nahi chahiye**, stack wali download ki hui key hi login ke kaam
aayegi.

- Mumbai stack: `instance-20261217-2204`
- Hyderabad stack: `instance-20261218-1321`
- Har Apply try ke beech **2 minute gap** (rate limit par wait badhta hai)
- Ek time par ek hi Apply job, duplicate kabhi nahi
- Server bante hi **Telegram alert**, account ke naam ke saath

## Secrets (total 6)

Repo **Settings → Secrets and variables → Actions → New repository secret**
me ye banao:

- `MUMBAI_OCI_CONFIG` — Mumbai ke configuration file preview ka content
- `MUMBAI_OCI_KEY` — Mumbai ki API private key (`.pem`) ka content
- `HYDERABAD_OCI_CONFIG` — Hyderabad ke configuration preview ka content
- `HYDERABAD_OCI_KEY` — Hyderabad ki API private key ka content
- `TELEGRAM_BOT_TOKEN` — alert bot ka token (@BotFather se naya bot)
- `TELEGRAM_CHAT_ID` — tumhari Telegram chat ID (@userinfobot se)

Private key file kholne ki zarurat nahi, Mac Terminal se seedha copy karo:
`pbcopy < ~/Downloads/<file>.pem` phir secret me Cmd+V.

## Setup

1. Is zip ki **andar wali files** GitHub repo ke root me daalo
   (`.github` folder root par hona chahiye).
2. Upar wale 6 secret banao.
3. **Manual run se pehle Astro ko batao**, taaki wo purani 10-minute wali
   auto-apply dono account par pehle band kar de. Dono system ek saath
   chalenge to rate limit badhega.
4. Phir **Actions** tab me workflow manual run karo. Telegram par dono
   account ke "start ho gaya" alert aane chahiye.

## Dhyaan do

- **Private key aur bot token kabhi repo me commit mat karna**, sirf
  Secrets me daalna. Chat me bhi mat bhejna.
- **Private repo** me GitHub Actions ke free minutes jaldi khatm honge
  (2 account × roz ~22 ghante runner). Public repo me standard runner free
  hai, lekin write access sirf tumhare paas rakho.
- Server ban jaye to workflow band kar do: **Actions → workflow → ⋯ →
  Disable workflow**. Warna har 6 ghante run hota rahega.
- Public IP Oracle Console ke instance page par milega, login stack wali
  download ki hui SSH key se hoga.
