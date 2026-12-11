#!/usr/bin/env bash
# Переезд на новый пустой репозиторий GitHub.
#
# Что делает: собирает из текущего состояния один коммит без родителей,
# подставляет новый адрес в README и в документ передачи, отправляет ветку main
# в новый репозиторий. Содержимое кода не меняется, кроме двух ссылок.
#
# Запуск из каталога репозитория:
#   bash scripts/move_to_new_repo.sh --dry-run https://github.com/<владелец>/<имя>.git
#   bash scripts/move_to_new_repo.sh https://github.com/<владелец>/<имя>.git
#
# Новый репозиторий создаётся пустым, без README и лицензии: иначе первый push
# отклоняется как расходящаяся история.
#
# Старый репозиторий скрипт не удаляет и оставляет как remote `old-origin` —
# удаление делается в настройках GitHub после проверки нового.
set -Eeuo pipefail

NEW_URL=""
DRY_RUN=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
    -*) echo "Неизвестный параметр: $1" >&2; exit 2 ;;
    *) NEW_URL="$1"; shift ;;
  esac
done

step() { printf '\n== %s\n' "$1"; }
die() { printf 'Стоп: %s\n' "$1" >&2; exit 1; }

cd "$(git rev-parse --show-toplevel)"

step "Проверка"
[[ -n "$NEW_URL" ]] || die "укажите адрес нового репозитория: bash scripts/move_to_new_repo.sh https://github.com/<владелец>/<имя>.git"
[[ -z "$(git status --porcelain)" ]] || die "в рабочем каталоге есть незакоммиченные изменения"
[[ "$(git rev-parse --abbrev-ref HEAD)" == "main" ]] || die "переключитесь на ветку main"

# Письмо заказчику — разовый файл, в новой истории ему места нет.
if git ls-files --error-unmatch "ОТВЕТЫ-ЗАКАЗЧИКУ.md" >/dev/null 2>&1; then
  echo "внимание: в репозитории лежит ОТВЕТЫ-ЗАКАЗЧИКУ.md (письмо заказчику)."
  echo "         если письмо отправлено, уберите файл: git rm ОТВЕТЫ-ЗАКАЗЧИКУ.md"
fi

# Из адреса нужен вид "владелец/имя" — он идёт в бейдж и в ссылку документа.
SLUG="$(printf '%s' "$NEW_URL" \
  | sed -E 's#^git@[^:]+:##; s#^https?://[^/]+/##; s#\.git$##; s#/+$##')"
[[ "$SLUG" == */* ]] || die "не разобрать адрес: $NEW_URL (ожидается https://github.com/<владелец>/<имя>.git)"
OWNER="${SLUG%%/*}"
REPO="${SLUG#*/}"
[[ -n "$OWNER" && -n "$REPO" && "$REPO" != */* ]] || die "не разобрать адрес: $NEW_URL"

OLD_URL="$(git remote get-url origin 2>/dev/null || true)"
[[ "$NEW_URL" != "$OLD_URL" ]] || die "новый адрес совпадает с текущим origin"

echo "новый репозиторий: $OWNER/$REPO"
echo "новый адрес:       $NEW_URL"
echo "текущий origin:    ${OLD_URL:-нет}"

if [[ "$DRY_RUN" == "1" ]]; then
  step "План (--dry-run: ничего не изменено)"
  echo "1. README.md и HANDOVER.md получают адрес $OWNER/$REPO"
  echo "2. дерево -> один коммит без родителей"
  echo "3. git push -u origin main в новый репозиторий"
  echo "4. старый адрес остаётся как remote old-origin"
  exit 0
fi

step "Адрес в документах"
python3 - "$OWNER" "$REPO" <<'PY'
import re
import sys
from pathlib import Path

owner, repo = sys.argv[1], sys.argv[2]

readme = Path("README.md")
text = readme.read_text(encoding="utf-8")
text = re.sub(
    r"\[!\[CI\]\(https://github\.com/[^)]+/actions/workflows/ci\.yml/badge\.svg\)\]"
    r"\(https://github\.com/[^)]+/actions/workflows/ci\.yml\)",
    f"[![CI](https://github.com/{owner}/{repo}/actions/workflows/ci.yml/badge.svg)]"
    f"(https://github.com/{owner}/{repo}/actions/workflows/ci.yml)",
    text,
)
readme.write_text(text, encoding="utf-8")

handover = Path("HANDOVER.md")
text = handover.read_text(encoding="utf-8")
text = re.sub(
    r"Код: `https://github\.com/[^`]+`, рабочая ветка",
    f"Код: `https://github.com/{owner}/{repo}`, рабочая ветка",
    text,
)
handover.write_text(text, encoding="utf-8")
print("ссылки обновлены")
PY

step "Сборка одного коммита"
# Сравнивать с предыдущим деревом, а не со списком файлов нового коммита: в
# коммите без родителей каждый файл выглядит добавленным.
PREV_COMMIT="$(git rev-parse HEAD)"
TMP_BRANCH="new-repo-$(date +%s)"
git checkout --orphan "$TMP_BRANCH" >/dev/null
git rm -rf --cached -q .
git add -A
git commit -q -m "Портал обучения «Каркас Тайги»"
CHANGED="$(git diff --name-only "$PREV_COMMIT" HEAD | grep -v '^$' || true)"
UNEXPECTED="$(printf '%s\n' "$CHANGED" | grep -vE '^(README\.md|HANDOVER\.md)$' || true)"
if [[ -n "$UNEXPECTED" ]]; then
  git checkout -q main
  git branch -D "$TMP_BRANCH" >/dev/null
  die "в коммит попало лишнее: $UNEXPECTED"
fi
echo "изменено файлов: $(printf '%s\n' "$CHANGED" | grep -c . || true) — README.md, HANDOVER.md"
if [[ -z "$CHANGED" ]]; then
  echo "внимание: ссылки не изменились — возможно, адрес уже был подставлен"
fi
git branch -f main
git checkout -q main
git branch -D "$TMP_BRANCH" >/dev/null
echo "коммитов в истории: $(git rev-list --count HEAD)"

step "Отправка в новый репозиторий"
git remote remove new-origin 2>/dev/null || true
git remote add new-origin "$NEW_URL"
if ! git push -u new-origin main; then
  git remote remove new-origin
  die "push отклонён. Проверьте, что репозиторий создан пустым и у вас есть права"
fi

if git remote get-url old-origin >/dev/null 2>&1; then
  git remote remove old-origin
fi
if [[ -n "$OLD_URL" ]]; then
  git remote rename origin old-origin
fi
git remote rename new-origin origin
git branch --set-upstream-to=origin/main main >/dev/null 2>&1 || true
git remote prune origin >/dev/null 2>&1 || true

step "Готово"
echo "новый origin: $(git remote get-url origin)"
echo "старый:       $(git remote get-url old-origin 2>/dev/null || echo 'нет')"
echo "коммитов:     $(git rev-list --count HEAD)"
echo
echo "Дальше:"
echo "1. Проверить новый репозиторий в браузере: один коммит, ветка main по умолчанию."
echo "2. На сервере: git remote set-url origin $NEW_URL"
echo "3. Старый репозиторий удалить в Settings -> General -> Delete this repository."
echo "4. Никому не передавать доступ к старому репозиторию."
