# VPS సెటప్ గైడ్ - GC Follow-up యాప్ (Hostinger VPS, Ubuntu)

ఈ గైడ్ లో రహస్యాలు లేవు. GitHub లో ఉంచడం సురక్షితం.
కమాండ్‌లు English లో ఉన్నాయి, వాటిని అలాగే కాపీ చేయండి. `<...>` లో ఉన్నవి మీ విలువలతో మార్చండి.

---

## 0. ముందు తెలుసుకోవలసినవి (అతి ముఖ్యం)

1. **ఒకేసారి రెండు చోట్ల యాప్ నడపకూడదు.** PC లో, VPS లో రెండింటిలోనూ నడిస్తే ప్రతి అలర్ట్ మెయిల్, Teams రెండు సార్లు వెళ్తుంది, డేటాబేస్‌లు వేరైపోతాయి. మార్చే రోజున PC లోని యాప్‌ను ఆపాలి.
2. **IP అనుమతి (whitelist):** Plum ERP API, Webtel (E-way), IntuTrack API లు కొత్త సర్వర్ IP ని అనుమతించాలి. VPS IP ని ఆ మూడు వాళ్ళకు ఇచ్చి అనుమతి తీసుకోండి. లేకపోతే సింక్ ఆగిపోతుంది. ఇది ముందే చేయండి.
3. **ఆఫీస్ SQL Server (`OFFICE_DB`, 192.168.x.x):** ఇది ఆఫీస్ లోపలి నెట్‌వర్క్. VPS నుంచి చేరలేరు. ఆ "డ్రైవర్ వివరాలు" సింక్ ఆటోమేటిక్‌గా "skip" అవుతుంది, యాప్ ఆగదు (డ్రైవర్ పేరు, ఫోన్ GC రిపోర్ట్ నుంచే వస్తాయి).
4. **`config.py` లో Windows దారులు (paths):** `GRAPH_CERT_KEY`, `GRAPH_CERT_FILE` ఇప్పుడు `D:\...` అని ఉన్నాయి. VPS లో ఇవి Linux దారులుగా మార్చాలి (క్రింద దశ 7).
5. **డొమైన్:** HTTPS కోసం డొమైన్ పేరు కావాలి (ఉదా. `gc.pbltransport.co.in`). ఆఫీస్ IT టీమ్ DNS లో ఒక `A` రికార్డ్ చేర్చాలి: `gc` → VPS IP.

---

## 1. VPS తయారీ (Hostinger లో)

1. Hostinger ఖాతాలో VPS తీసుకోండి. OS: **Ubuntu 24.04 LTS** ఎంచుకోండి (పాత Ubuntu 22.04 కూడా సరే).
2. Hostinger పానెల్ లో **VPS IP చిరునామా**, **root పాస్‌వర్డ్** చూడండి (లేదా SSH కీ పెట్టండి).
3. మీ PC (PowerShell) నుంచి కనెక్ట్ అవ్వండి:

```powershell
ssh root@<VPS_IP>
```

---

## 2. సర్వర్ మొదటి సెటప్ (root గా)

```bash
apt update && apt -y upgrade
apt -y install python3 python3-venv python3-pip git nginx certbot python3-certbot-nginx ufw fail2ban sqlite3
timedatectl set-timezone Asia/Kolkata
date
```

**టైమ్‌జోన్ ముఖ్యం:** యాప్ లో "3 గంటలకు ఒకసారి", "ఈరోజు/నిన్న" లెక్కలు సర్వర్ సమయంపై ఆధారపడతాయి. `date` లో భారత సమయం కనిపించాలి.

### యాప్ కోసం ప్రత్యేక యూజర్ (root గా నడపకూడదు)
```bash
adduser --disabled-password --gecos "" gcapp
```

### Firewall (80, 443, SSH మాత్రమే తెరవండి)
```bash
ufw allow OpenSSH
ufw allow 80
ufw allow 443
ufw --force enable
ufw status
```

> 8000 పోర్ట్ ను **తెరవకండి.** యాప్ లోపల 127.0.0.1 లోనే ఉంటుంది, బయటి నుంచి Nginx ద్వారా మాత్రమే వస్తారు.

---

## 3. GitHub నుంచి కోడ్ తెచ్చుకోవడం

repo **Private** కాబట్టి లాగిన్ కావాలి. సులభమైన పద్ధతి: GitHub లో **Personal Access Token** (Settings → Developer settings → Personal access tokens → Fine-grained, ఈ repo కు "Contents: Read-only" మాత్రమే).

```bash
su - gcapp
git clone https://github.com/PBL7777/gc-followup.git
# username అడిగితే: PBL7777, password అడిగితే: పై token ని పేస్ట్ చేయండి
cd gc-followup
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
```

> Token ను ఎవరికీ పంపకండి, చాట్ లో పెట్టకండి.

---

## 4. రహస్య ఫైళ్ళు VPS కి కాపీ చేయడం (GitHub ద్వారా కాదు)

మీ **PC లో PowerShell లో** (VPS లో కాదు). OneDrive లోని `latest` ఫోల్డర్ నుంచి కాపీ చేయవచ్చు, లేదా అసలు ఫోల్డర్ నుంచి:

```powershell
cd "D:\RP Automations\GC Penidng"
scp config.py gcapp@<VPS_IP>:/home/gcapp/gc-followup/config.py
scp -r certs gcapp@<VPS_IP>:/home/gcapp/gc-followup/certs
```

(`gcapp` యూజర్ తో SSH చేయాలంటే root గా `passwd gcapp` పెట్టండి లేదా SSH కీ చేర్చండి. లేదా root తో కాపీ చేసి `chown -R gcapp:gcapp /home/gcapp/gc-followup` చేయండి.)

VPS లో అనుమతులు కఠినం చేయండి:
```bash
chmod 600 /home/gcapp/gc-followup/config.py
chmod 700 /home/gcapp/gc-followup/certs
chmod 600 /home/gcapp/gc-followup/certs/*
```

---

## 5. డేటాబేస్ మార్చడం (మార్పు రోజున మాత్రమే)

> **ఇది చేసే ముందు PC లో యాప్‌ను ఆపండి** (start.bat కిటికీ మూసేయండి), అప్పుడే డేటా తాజాగా ఉంటుంది.

PC లో తాజా బ్యాకప్ తీసి కాపీ చేయండి:
```powershell
cd "D:\RP Automations\GC Penidng"
.\backup.bat
scp gc_app.db gcapp@<VPS_IP>:/home/gcapp/gc-followup/gc_app.db
```
ఇంకా `uploads` ఫోల్డర్ (డ్రైవర్ ఫైళ్ళు) కూడా:
```powershell
scp -r uploads gcapp@<VPS_IP>:/home/gcapp/gc-followup/uploads
```

---

## 6. `config.py` VPS కోసం మార్చడం

VPS లో (`nano /home/gcapp/gc-followup/config.py`):

```python
# Microsoft certificate: Windows దారి బదులు Linux దారి
GRAPH_CERT_KEY  = "/home/gcapp/gc-followup/certs/gc_alerts_key.pem"
GRAPH_CERT_FILE = "/home/gcapp/gc-followup/certs/gc_alerts.cer"

# డ్రైవర్ లింక్ ఇకపై శాశ్వత డొమైన్ తో
PUBLIC_BASE_URL = "https://<YOUR_DOMAIN>"
```
సేవ్: `Ctrl+O`, Enter, `Ctrl+X`.

---

## 7. యాప్ ను శాశ్వత సర్వీస్ గా నడపడం

```bash
exit            # gcapp నుంచి root కి తిరిగి
cp /home/gcapp/gc-followup/deploy/gc-followup.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now gc-followup
systemctl status gc-followup
```
`active (running)` కనిపించాలి. లోపం ఉంటే చూడండి:
```bash
journalctl -u gc-followup -n 50 --no-pager
```

ఇది VPS రీస్టార్ట్ అయినా, యాప్ క్రాష్ అయినా **ఆటోమేటిక్‌గా మళ్ళీ మొదలవుతుంది.**

---

## 8. డొమైన్ + HTTPS (Nginx + Let's Encrypt, ఉచితం)

DNS రికార్డ్ (`<YOUR_DOMAIN>` → VPS IP) ప్రచారం అయ్యాక:

```bash
cp /home/gcapp/gc-followup/deploy/nginx-gc-followup.conf /etc/nginx/sites-available/gc-followup
sed -i 's/YOUR_DOMAIN/<YOUR_DOMAIN>/' /etc/nginx/sites-available/gc-followup
ln -s /etc/nginx/sites-available/gc-followup /etc/nginx/sites-enabled/
rm -f /etc/nginx/sites-enabled/default
nginx -t && systemctl reload nginx
certbot --nginx -d <YOUR_DOMAIN>
```
certbot ఈమెయిల్ అడుగుతుంది, నిబంధనలు అంగీకరించండి, "redirect HTTP to HTTPS" ఎంచుకోండి. సర్టిఫికేట్ 90 రోజులకు ఒకసారి **ఆటోమేటిక్‌గా** పునరుద్ధరణ అవుతుంది.

తెరిచి చూడండి: `https://<YOUR_DOMAIN>/login`

---

## 9. రోజువారీ బ్యాకప్ (VPS లో)

```bash
su - gcapp
crontab -e
```
చివరలో ఈ లైన్ చేర్చండి (రాత్రి 10 కి):
```
0 22 * * *  /home/gcapp/gc-followup/deploy/backup_vps.sh >> /home/gcapp/backups/backup.log 2>&1
```
ఇది చివరి 14 రోజుల కాపీలను `/home/gcapp/backups/` లో ఉంచుతుంది.

**ముఖ్యం:** ఇవి VPS లోనే ఉంటే VPS పోతే బ్యాకప్ కూడా పోతుంది. వారానికి ఒకసారి తాజా `.db` ను మీ PC / OneDrive కు తెచ్చుకోండి:
```powershell
scp gcapp@<VPS_IP>:/home/gcapp/backups/gc_app_<తేదీ>.db "D:\OneDrive - P.B.L TRANSPORT CORPORATION PRIVATE LIMITED\GC follow up App\Daily Backup\db\"
```
Hostinger పానెల్ లో VPS "snapshot/backup" సౌకర్యం ఉంటే అదీ ఆన్ చేయండి.

---

## 10. పరీక్ష జాబితా (మార్చే రోజున)

- [ ] `https://<YOUR_DOMAIN>/login` తెరుచుకుంటుంది, లాగిన్ అవుతుంది
- [ ] డాష్‌బోర్డ్ లో GC లు, కార్డ్ సంఖ్యలు PC లో కనిపించినట్లే ఉన్నాయి
- [ ] 5 నిమిషాల తరువాత "Last sync" సమయం తాజాగా ఉంది (సింక్ నడుస్తోంది, IP అనుమతి సరి)
- [ ] ఒక GC లో **Mail** పంపి చూడండి → "Alerts sent" లో కనిపిస్తుంది
- [ ] ఒక GC లో **Teams** సందేశం చేరుతోంది
- [ ] **Docs** లింక్ `https://<YOUR_DOMAIN>/u/...` రూపంలో వస్తోంది; ఫోన్ (మొబైల్ డేటా) లో తెరిచి ఫోటో అప్‌లోడ్ చేసి చూడండి; Plum లో చేరిందో చూడండి
- [ ] E-way (Webtel) కార్డ్‌లు నింపబడ్డాయి
- [ ] IntuTrack లొకేషన్ లు వస్తున్నాయి
- [ ] PC లో పాత యాప్, పాత tunnel రెండూ ఆపేశారు

---

## 11. కోడ్ అప్‌డేట్ చేయడం (తరువాత)

PC లో కోడ్ మార్చి GitHub కి push చేశాక, VPS లో:
```bash
su - gcapp
cd gc-followup
git pull
exit
sudo systemctl restart gc-followup
```
(config.py, gc_app.db, certs ను git pull మార్చదు, అవి `.gitignore` లో ఉన్నాయి.)

---

## 12. సమస్యలు వస్తే

| లక్షణం | ఎక్కడ చూడాలి |
|---|---|
| సైట్ తెరుచుకోదు | `systemctl status gc-followup`, `systemctl status nginx` |
| యాప్ లోపాలు | `journalctl -u gc-followup -n 100 --no-pager` |
| సింక్ ఆగింది | యాప్ లాగ్ లో "403 / forbidden / timeout" → IP అనుమతి లేదు |
| మెయిల్ వెళ్ళడం లేదు | config లో cert దారులు సరిగా ఉన్నాయా (`ls -l /home/gcapp/gc-followup/certs`) |
| HTTPS లోపం | `certbot renew --dry-run` |
| Nginx లోపం | `nginx -t` |

## 13. తిరిగి PC కి మారాలంటే (రక్షణ ప్రణాళిక)
VPS లో `systemctl stop gc-followup` చేసి, తాజా `gc_app.db` ను PC కి తెచ్చి, PC లో `start.bat` నడపండి. PC ని అప్పటివరకు తాకకుండా ఉంచితే ఏ క్షణమైనా తిరిగి వెళ్ళవచ్చు. కొన్ని రోజులు రెండూ సిద్ధంగా ఉంచుకోండి (కానీ ఒకేసారి ఒకటే నడవాలి).

## 14. భద్రతా నియమాలు (రోజువారీ)
- `config.py`, `certs/`, టోకెన్‌లు: ఎవరికీ పంపకండి.
- SSH కి పాస్‌వర్డ్ బదులు కీ వాడండి (ఉద్యోగం మారిన వారి కీ తొలగించండి).
- అడ్మిన్ పాస్‌వర్డ్‌లు బలంగా (12+ అక్షరాలు).
- Ubuntu అప్‌డేట్‌లు నెలకొకసారి: `apt update && apt -y upgrade`.
- Hostinger ఖాతా, GitHub ఖాతా రెండింటికీ 2-factor ఆన్ చేయండి.
