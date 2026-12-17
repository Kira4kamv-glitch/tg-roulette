#!/data/data/ai.antigem/files/usr/bin/bash
# tg-roulette launcher:  ./run.sh start|stop|status|log
DIR="$(cd "$(dirname "$0")" && pwd)"
LOG="$HOME/.config/tg-roulette/bot.log"
PID="$HOME/.config/tg-roulette/bot.pid"
mkdir -p "$HOME/.config/tg-roulette"

case "$1" in
  start)
    if [ -f "$PID" ] && kill -0 "$(cat "$PID")" 2>/dev/null; then echo "already running (pid $(cat $PID))"; exit 0; fi
    nohup python3 -u "$DIR/bot.py" >> "$LOG" 2>&1 &
    echo $! > "$PID"
    echo "started (pid $(cat $PID))  log: $LOG"
    ;;
  stop)
    [ -f "$PID" ] && kill "$(cat "$PID")" 2>/dev/null && rm -f "$PID" && echo "stopped" || echo "not running"
    ;;
  status)
    if [ -f "$PID" ] && kill -0 "$(cat "$PID")" 2>/dev/null; then echo "running (pid $(cat $PID))"; else echo "not running"; fi
    ;;
  log)
    tail -n 40 "$LOG"
    ;;
  *)
    echo "usage: $0 start|stop|status|log";;
esac
