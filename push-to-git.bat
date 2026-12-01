@echo off
cd /d "E:\REHAAN X BOT"
if exist .git rmdir /s /q .git
if exist __pycache__ rmdir /s /q __pycache__
git init
git config user.name "karlsays01-prog"
git config user.email "shakti@example.com"
git add bot.py requirements.txt Procfile deploy-guide.md
git commit -m "Add rehan x bot with FamPay API integration and admin password auth"
git branch -M main
git remote add origin https://github.com/karlsays01-prog/rehaanxbot.git
git push -u origin main
echo Done! Now go to railway.app to connect the repo.
pause