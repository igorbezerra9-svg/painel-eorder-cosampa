@echo off
rem Teste do robo do Controle no Prazo (NAO publica nada). Abre o Chrome, pede usuario/senha aqui na tela e imprime as tabelas.
cd /d "%~dp0"
where python >nul 2>nul && (python eorder_controle_robo.py --testar) || (py -3 eorder_controle_robo.py --testar)
echo.
echo ===== Fim. Copie o texto acima e mande pro Claude (se aparecer controle_diagnostico_*.txt na pasta Downloads, mande tambem). =====
pause
