#!/usr/bin/env bash
# Пересобирает историю репозитория в одну точку входа.
#
# Что делает: сохраняет полную историю в git bundle, собирает из текущего
# состояния дерево без родителей и перезаписывает им ветку main на GitHub.
# Содержимое файлов не меняется — меняется только история коммитов.
#
# Запуск из каталога репозитория:
#   bash scripts/reset_git_history.sh --dry-run     # показать план, ничего не менять
#   bash scripts/reset_git_history.sh               # переписать историю main
#   bash scripts/reset_git_history.sh --prune       # ещё и удалить остальные ветки на GitHub
#
# Перед запуском нужны права на push в main. Если в настройках репозитория
# включена защита ветки main (branch protection) или правила Rulesets,
# force-push будет отклонён: сначала отключите защиту, после — включайте обратно.
#
# Восстановление из копии:
#   git clone /srv/backups/corelms-history-YYYY-MM-DD.bundle corelms-restored
set -Eeuo pipefail

BRANCH="main"
BACKUP_DIR="/srv/backups"
COMMIT_MSG="Портал обучения «Каркас Тайги»"
DRY_RUN=0
PRUNE=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --prune) PRUNE=1; shift ;;
    --backup-dir) BACKUP_DIR="$2"; shift 2 ;;
    --message) COMMIT_MSG="$2"; shift 2 ;;
    -h|--help) sed -n '2,19p' "$0"; exit 0 ;;
    *) echo "Неизвестный параметр: $1" >&2; exit 2 ;;
  esac
done

step() { printf '\n== %s\n' "$1"; }
die() { printf 'Стоп: %s\n' "$1" >&2; exit 1; }

cd "$(git rev-parse --show-toplevel)"

step "Проверка состояния"
[[ -z "$(git status --porcelain)" ]] || die "в рабочем каталоге есть незакоммиченные изменения — сначала сохраните или отмените их"
git remote get-url origin >/dev/null 2>&1 || die "не настроен remote origin"
CURRENT="$(git rev-parse --abbrev-ref HEAD)"
[[ "$CURRENT" == "$BRANCH" ]] || die "переключитесь на ветку $BRANCH (сейчас $CURRENT)"
COMMITS="$(git rev-list --count HEAD)"
echo "ветка:      $CURRENT"
echo "коммитов:   $COMMITS"
echo "origin:     $(git remote get-url origin)"
echo "новое имя:  $COMMIT_MSG"

if [[ "$DRY_RUN" == "1" ]]; then
  step "План (--dry-run: ничего не изменено)"
  echo "1. git bundle create $BACKUP_DIR/corelms-history-$(date +%F).bundle --all"
  echo "2. дерево текущего состояния -> один коммит без родителей"
  echo "3. git push --force-with-lease origin $BRANCH"
  [[ "$PRUNE" == "1" ]] && echo "4. удалить на GitHub все ветки, кроме $BRANCH"
  exit 0
fi

step "Копия истории"
mkdir -p "$BACKUP_DIR"
BUNDLE="$BACKUP_DIR/corelms-history-$(date +%F_%H-%M-%S).bundle"
git bundle create "$BUNDLE" --all
git bundle verify "$BUNDLE" >/dev/null
echo "история сохранена: $BUNDLE ($(du -h "$BUNDLE" | cut -f1))"

step "Сборка одного коммита"
# Слепок содержимого до пересборки: после неё дерево обязано совпасть байт в байт,
# иначе на сервер уедет другой код.
TREE_BEFORE="$(git rev-parse "HEAD^{tree}")"
TMP_BRANCH="history-reset-$(date +%s)"
git checkout --orphan "$TMP_BRANCH" >/dev/null
git rm -rf --cached -q .
git add -A
git commit -q -m "$COMMIT_MSG"
TREE_AFTER="$(git rev-parse "HEAD^{tree}")"
if [[ "$TREE_BEFORE" != "$TREE_AFTER" ]]; then
  git checkout -q "$BRANCH"
  git branch -D "$TMP_BRANCH" >/dev/null
  die "содержимое изменилось при пересборке ($TREE_BEFORE -> $TREE_AFTER) — ничего не отправлено"
fi
echo "содержимое совпадает: $TREE_AFTER"
git branch -f "$BRANCH"
git checkout -q "$BRANCH"
git branch -D "$TMP_BRANCH" >/dev/null

echo "теперь коммитов: $(git rev-list --count HEAD)"
git log --oneline

step "Отправка на GitHub"
if ! git push --force-with-lease origin "$BRANCH"; then
  echo
  echo "Push отклонён. Чаще всего это защита ветки: GitHub -> Settings -> Branches"
  echo "и Settings -> Rulesets. После отключения защиты повторите запуск."
  echo "История уже сохранена в $BUNDLE — ничего не потеряно."
  exit 1
fi

step "Чистка локальных ссылок"
# Ветки и reflog остаются только в этом клоне, но человек, открывший его после
# передачи, не должен видеть рабочие ветки прошлой разработки. Все они есть в bundle.
# || true — иначе при одной ветке grep вернёт 1 и pipefail остановит скрипт
while read -r b; do
  [[ -z "$b" ]] && continue
  git branch -D "$b" >/dev/null || echo "ветку $b удалить не удалось"
done < <(git branch --format='%(refname:short)' | grep -vx "$BRANCH" || true)
git reflog expire --expire=now --all
git gc --prune=now --quiet

if [[ "$PRUNE" == "1" ]]; then
  step "Удаление остальных веток на GitHub"
  while read -r b; do
        [[ -z "$b" ]] && continue
        echo "удаляю ветку: $b"
        git push origin --delete "$b" || echo "не удалось удалить $b (возможно, защищена)"
  done < <(git ls-remote --heads origin \
    | awk -v keep="refs/heads/$BRANCH" '$2 != keep { sub("refs/heads/", "", $2); print $2 }' || true)
  git remote prune origin
fi

REMOTE_HEAD="$(git ls-remote origin "refs/heads/$BRANCH" | cut -f1)"
LOCAL_HEAD="$(git rev-parse HEAD)"
if [[ "$REMOTE_HEAD" != "$LOCAL_HEAD" ]]; then
  die "на GitHub в $BRANCH другой коммит ($REMOTE_HEAD) — проверьте результат перед передачей"
fi

step "Готово"
echo "история: 1 коммит, содержимое файлов не изменилось (дерево $TREE_AFTER)"
echo "копия:   $BUNDLE"
echo "дальше:  остальным участникам склонировать репозиторий заново,"
echo "         в старых клонах выполнить git fetch --all && git reset --hard origin/$BRANCH"
