# REHABOT Railway Deploy Guide
## Step-by-step (copy paste into your Windows terminal)

### 1. Create GitHub Repo first
- Go to github.com -> New repository
- Name: `rehanbot` (or anything)
- Make it PRIVATE
- Don't init README / .gitignore
- Copy the remote URL (https://github.com/YOU/rehanbot.git)

### 2. Set up Git properly
```cmd
cd "E:\REHAAN X BOT"
git init
git config user.name "yourname"
git config user.email "youremail"
```

### 3. Add all files and push
```cmd
git add .
git commit -m "Initial release"
git branch -M main
git remote add origin https://github.com/YOU/rehanbot.git
git push -u origin main
```
Replace `YOU` and `rehanbot` with YOUR actual username and repo name.

### 4. Deploy on Railway
1. Go to railway.app
2. Login with GitHub
3. Click **New Project** → **Deploy from GitHub repo**
4. Select your `rehanbot` repo
5. Wait ~2 minutes for auto-deploy

### 5. Add Environment Variables
In Railway dashboard → Variables tab:

| Variable | Value |
|----------|-------|
| BOT_TOKEN | 9018930501:AAGpd6GUpJ23Lkb0_iHI7Of1PVcJv2pCb1M |
| ADMIN_PASSWORD | rehaan2026 |
| FAMPAY_API_KEY | fam_399d454fc242f112b8df35fe59c52aca8610720f |
| GMAIL_ADDRESS | asyedaltaf135@gmail.com |
| GMAIL_APP_PASSWORD | dqcdmacxigzfbjic |
| DB_PATH | ./rehan_store.db |
| STORE_NAME | 𝑹𝑬𝑯𝑨𝑵 𝑿 𝑺𝑻𝑶𝑹𝑬 |

### 6. Add Persistent Storage (IMPORTANT)
Railway → Your Service → Storage → **Create Volume**
- Mount point: `/railway/storage`
- Name: `db-storage`

Then update DB_PATH env var to:
```
DB_PATH=/railway/storage/rehan_store.db
```

### 7. Restart
Click Settings → Variables → Save (auto restarts). Bot will now be live!

### Important Notes
- Free tier gives ~$5/month equivalent (~500 hours)
- Bot may restart after ~55 min but data persists on volume
- Check logs: Railway → Deployments → click latest → View Logs