# config.example.py - TEMPLATE. Copy this file to config.py and fill in your own values.
# config.py holds passwords and keys: NEVER put it on GitHub (it is listed in .gitignore).
ERP_API_URL = ""
ERP_API_KEY = ""
ERP_REPORT_NAME = ""

OFFICE_DB = ("DRIVER={SQL Server};"
             "SERVER=192.168.1.10;DATABASE=GCPENDING;UID=your_user;PWD=your_password")

SESSION_SECRET = ""

# IntuTrack official API (Basic auth)
INTUTRACK_API_URL = ""
INTUTRACK_AUTH = ""

# IntuTrack login: fill USER and PASS and the Authorization header is built automatically.
# (If both are left empty, the INTUTRACK_AUTH value above is used as it is.)
INTUTRACK_USER = ""
INTUTRACK_PASS = ""
if INTUTRACK_USER and INTUTRACK_PASS:
    import base64 as _b64
    INTUTRACK_AUTH = "Basic " + _b64.b64encode(f"{INTUTRACK_USER}:{INTUTRACK_PASS}".encode()).decode()

# Public address of the app for driver upload links (leave empty to use the address staff are browsing from).
# Example after Step 5: PUBLIC_BASE_URL = "https://gc.example.com"
PUBLIC_BASE_URL = ""

# ---- E-way bill (Webtel GSP) ----  fill these in; never share them in chat
EWB_URL = ""   # Webtel LIVE base URL (from Eway_Live V_2.5.pdf)
EWB_PRINT_URL = ""   # E-way bill print (summary)
EWB_AUTH = ""  # as given by Webtel
EWB_CDKEY = ""        # 
EWB_EF_USER = ""      # 
EWB_EF_PASS = ""      # 
EWB_USER = ""         # NIC E-way bill portal user name
EWB_PASS = ""         # NIC E-way bill portal password
EWB_GSTIN = ""        # P.B.L. Transport GSTIN
# If EWB_AUTH is left empty, use  EF user:::EF password  (same GUID pair the ERP uses)
if not EWB_AUTH and EWB_EF_USER and EWB_EF_PASS:
    EWB_AUTH = EWB_EF_USER + ":::" + EWB_EF_PASS
ERP_REMARKS_ON = True


# ---- Alerts: e-mail (Microsoft 365 / any SMTP) and Microsoft Teams channel ----
# Fill these yourself. Leave empty to keep the buttons disabled.
SMTP_HOST = ""
SMTP_PORT = 587
SMTP_USER = ""          # sending mailbox, e.g. alerts@yourcompany.com
SMTP_PASS = ""          # its password / app password
SMTP_FROM = ""          # leave empty to use SMTP_USER
# Teams: channel > ... > Workflows > "Post to a channel when a webhook request is received" > copy the URL here
TEAMS_WEBHOOK_URL = ""

# ---- Automatic alert every 3 hours: "Unloaded in Plum, Trip Not Ended in IntuTrack" ----
ALERT_ON = True                 # set False to stop the automatic mails
ALERT_EVERY_HOURS = 3
TEAMS_CHANNEL_EMAIL = ""        # Teams channel > ... > Get email address (summary of all GCs is posted there)
ALERT_CC = ""                   # optional extra recipient (e.g. a manager), gets the full summary

# Teams via Power Automate: "card" = Teams Workflows webhook template; "simple" = your own HTTP-trigger flow
# (simple sends JSON: {"to": "<person e-mail or empty>", "subject": "...", "text": "..."})
TEAMS_PAYLOAD = ""

# ---- E-mail through Microsoft Graph (works with Security Defaults; no SMTP needed) ----
# Entra admin center > App registrations > New > API permissions > Microsoft Graph > Application > Mail.Send > Grant admin consent
# > Certificates & secrets > New client secret. Mail is sent from SMTP_USER's mailbox.
GRAPH_TENANT_ID = ""
GRAPH_CLIENT_ID = ""
GRAPH_CLIENT_SECRET = ""

# Certificate sign-in for Graph (used when client secrets are blocked by tenant policy).
# Upload certs\gc_alerts.cer in the app registration > Certificates & secrets > Certificates.
GRAPH_CERT_KEY = ""
GRAPH_CERT_FILE = ""

# Teams personal messages via Power Automate: the app sends one relay mail per person to this mailbox
# (subject "[TEAMS] person@company.com | N GC(s)...") and a flow posts it to that person in Teams. Empty = off.
TEAMS_RELAY_MAIL = ""  # mailbox that receives the [TEAMS] relay messages

# Teams relay as a rich Adaptive Card (needs the flow to use "Post card in a chat or channel"). False = old HTML message.
TEAMS_CARD = True

# ERP Users API (employee list): report name given by ERP team. Fill it here yourself.
ERP_USERS_REPORT = ""

# Attach documents to the GC in Plum (share attachment API). Fill the key yourself; keep ERP_ATTACH_ON = False until it is filled.
ERP_ATTACH_ON = True
ERP_ATTACH_KEY = ""
ERP_ATTACH_AUTO = True          # attach driver uploads automatically (False = only the Send to Plum button)
ERP_ATTACH_SUBJECT = ""       # Plum accepts only this subject
