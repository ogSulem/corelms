"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";

import { AppShell } from "@/components/app/shell";
import { InsightCard } from "@/components/app/insight-card";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { ContinueCard } from "@/app/dashboard/continue-card";
import { apiFetch } from "@/lib/api";
import { throttleRefresh } from "@/lib/refresh-throttle";
import { useAuth } from "@/lib/hooks/use-auth";

type AssignmentItem = {
  id: string;
  type: string;
  target_id: string;
  status: string;
  priority: number;
  deadline: string | null;
  // Название цели и ссылка: счётчик без них не объясняет, что именно «в работе».
  title?: string | null;
  href?: string | null;
};

type ProgressSummary = {
  modules_total: number;
  modules_completed: number;
  steps_total: number;
  steps_completed: number;
  percent: number;
};

export default function DashboardPage() {
  const { user } = useAuth();
  const [assignments, setAssignments] = useState<AssignmentItem[]>([]);
  const [progress, setProgress] = useState<ProgressSummary | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [quoteNonce, setQuoteNonce] = useState(0);

  const telegramSuppliersBaseUrl = String(process.env.NEXT_PUBLIC_TELEGRAM_SUPPLIERS_BASE_URL || "").trim();

  // Просроченные и текущие задания показываем вместе: статус «overdue» — это
  // всё ещё работа, а не завершённая задача.
  const activeAssignments = assignments.filter((a) => a.status !== "completed");

  const loadInFlightRef = useRef(false);
  const lastLoadAtRef = useRef(0);
  // Данные уже показывались: фоновая перезагрузка не должна подменять экран
  // скелетами (из-за этого страница «мигала» при каждом возврате на вкладку).
  const hasDataRef = useRef(false);

  async function loadData() {
    const now = Date.now();
    if (loadInFlightRef.current) return;
    if (now - Number(lastLoadAtRef.current || 0) < 2500) return;
    loadInFlightRef.current = true;
    lastLoadAtRef.current = now;
    try {
      if (!hasDataRef.current) {
        setError(null);
        setLoading(true);
      }
      // /me/profile больше не нужен: блок «цель дня» убран, а сводка и задания
      // приходят двумя запросами вместо трёх.
      const [as, pr] = await Promise.all([
        apiFetch<{ items: AssignmentItem[] }>("/me/assignments"),
        apiFetch<ProgressSummary>("/me/progress-summary"),
      ]);
      setAssignments(as.items || []);
      setProgress(pr || null);
      hasDataRef.current = true;
    } catch (e) {
      const anyErr = e as any;
      const msg = e instanceof Error ? e.message : "Не удалось загрузить данные";
      const rid = String(anyErr?.requestId || anyErr?.request_id || "").trim();
      if (!hasDataRef.current) setError((msg || "Не удалось загрузить данные") + (rid ? ` (код: ${rid})` : ""));
    } finally {
      setLoading(false);
      loadInFlightRef.current = false;
    }
  }

  useEffect(() => {
    setQuoteNonce(Date.now());
    loadData();
  }, []);

  useEffect(() => {
    const onRefresh = (e: any) => {
      try {
        const reason = String(e?.detail?.reason || "").trim().toLowerCase();
        if (reason === "keepalive") return;
      } catch {
      }
      void loadData();
    };

    let lastHiddenAt = 0;
    // `focus` приходит и при клике по адресной строке: без троттлинга каждое
    // такое событие тянуло два запроса и перерисовывало карточки.
    const onFocus = throttleRefresh(() => void loadData(), 30_000);
    const onVisibility = () => {
      const st = document.visibilityState;
      if (st === "hidden") {
        lastHiddenAt = Date.now();
        return;
      }
      if (st === "visible") {
        const hiddenForMs = lastHiddenAt ? Date.now() - lastHiddenAt : 0;
        if (hiddenForMs >= 30_000) void loadData();
      }
    };

    window.addEventListener("corelms:refresh-me", onRefresh as EventListener);
    window.addEventListener("focus", onFocus);
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      window.removeEventListener("corelms:refresh-me", onRefresh as EventListener);
      window.removeEventListener("focus", onFocus);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, []);

  return (
    <AppShell>
      <div className="mx-auto flex w-full min-w-0 max-w-7xl flex-col px-4 py-6 sm:px-6 lg:py-10">
        {error ? (
          <div className="mb-6 rounded-2xl border border-rose-500/20 bg-rose-500/5 p-4 text-sm text-rose-400 font-bold uppercase tracking-widest text-center">
            {error}
          </div>
        ) : null}
        {/* Top Section: Profile & Quote */}
        <div className="grid grid-cols-1 lg:grid-cols-12 gap-6 items-end mb-8">
          <div className="lg:col-span-7">
            <div className="mb-4">
              <div className="flex flex-wrap items-center gap-3">
                <Button
                  variant="outline"
                  size="sm"
                  className="rounded-2xl border-[#fe9900]/35 bg-[#fe9900]/10 hover:bg-[#fe9900]/15 hover:border-[#fe9900]/45 text-zinc-950 gap-2"
                  onClick={() => window.dispatchEvent(new CustomEvent("corelms:open-quickstart"))}
                >
                  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
                    <path
                      d="M12 22c5.523 0 10-4.477 10-10S17.523 2 12 2 2 6.477 2 12s4.477 10 10 10Z"
                      stroke="currentColor"
                      strokeWidth="2"
                      strokeLinecap="round"
                      strokeLinejoin="round"
                    />
                    <path
                      d="M9.3 9.4a2.8 2.8 0 1 1 4.3 2.4c-.9.6-1.6 1.3-1.6 2.2v.3"
                      stroke="currentColor"
                      strokeWidth="2"
                      strokeLinecap="round"
                      strokeLinejoin="round"
                    />
                    <path d="M12 17.8h.01" stroke="currentColor" strokeWidth="3" strokeLinecap="round" />
                  </svg>
                  <span>Быстрый старт</span>
                </Button>
              </div>
            </div>
            <h1 className="break-words text-5xl sm:text-6xl font-black tracking-tighter text-zinc-950 leading-none uppercase">
              {user?.name ? user.name.split(' ')[0] : "TEAM"}
            </h1>
            {loading ? (
              <div className="mt-5">
                <Skeleton className="h-[72px] rounded-[24px] bg-zinc-100" />
              </div>
            ) : (
              <div className="mt-5">
                <div className="relative overflow-hidden rounded-[26px] border border-zinc-200 bg-white/70 backdrop-blur-xl p-5 shadow-2xl shadow-zinc-950/10">
                  <div className="absolute inset-0 pointer-events-none">
                    <div className="absolute -top-12 -left-12 h-40 w-40 rounded-full bg-[#fe9900]/18 blur-[70px]" />
                    <div className="absolute -bottom-12 -right-12 h-44 w-44 rounded-full bg-[#284e13]/14 blur-[70px]" />
                  </div>

                  <div className="relative">
                    <div className="flex items-end justify-between gap-4">
                      <div>
                        <div className="text-[10px] font-black uppercase tracking-[0.32em] text-zinc-500">Общий прогресс</div>
                        <div className="mt-2 text-sm font-black uppercase tracking-tight text-zinc-950">
                          {progress ? `${Number(progress.modules_completed || 0)} / ${Number(progress.modules_total || 0)} модулей зачтено` : "—"}
                        </div>
                        <div className="mt-1 text-[11px] font-bold text-zinc-600">
                          {progress ? `Актуальные материалы: ${Number(progress.steps_completed || 0)} / ${Number(progress.steps_total || 0)} шагов` : ""}
                        </div>
                      </div>

                      <div className="shrink-0 text-right">
                        <div className="text-[10px] font-black uppercase tracking-[0.32em] text-zinc-500">%</div>
                        <div className="mt-1 text-3xl font-black tracking-tighter text-zinc-950">
                          {progress ? `${Math.max(0, Math.min(100, Number(progress.percent || 0)))}%` : "0%"}
                        </div>
                      </div>
                    </div>

                    <div className="mt-4">
                      <div className="h-3 rounded-full bg-zinc-100 overflow-hidden border border-zinc-200">
                        <div
                          className="h-full rounded-full bg-gradient-to-r from-[#fe9900] to-[#284e13] transition-all duration-700"
                          style={{ width: `${progress ? Math.max(0, Math.min(100, Number(progress.percent || 0))) : 0}%` }}
                        />
                      </div>
                      <div className="mt-2 flex items-center justify-between text-[10px] font-black uppercase tracking-widest text-zinc-500">
                        <span>Старт</span>
                        <span>Финиш</span>
                      </div>
                    </div>
                  </div>
                </div>
              </div>
            )}
          </div>
          <div className="lg:col-span-5">
            {/* Карточка не делает запросов: ждать сводку, чтобы показать цитату,
                значит показывать скелет вместо готового блока. */}
            {(
              <div className="relative">
                <div className="pointer-events-none absolute -inset-1 bg-gradient-to-r from-[#fe9900]/25 to-[#284e13]/15 rounded-[32px] blur opacity-25" />
                <div className="relative border border-zinc-200 bg-white/70 backdrop-blur-xl rounded-[28px] overflow-hidden shadow-2xl shadow-zinc-950/10">
                  <InsightCard nonce={quoteNonce} />
                </div>
                {telegramSuppliersBaseUrl ? (
                  <div className="mt-4">
                    <Button asChild className="w-full rounded-2xl bg-[#229ED9] hover:bg-[#1b8bbf] text-white gap-2">
                      <a href={telegramSuppliersBaseUrl} target="_blank" rel="noreferrer">
                        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
                          <path
                            d="M21.8 4.7c.3-1.3-1-2.3-2.2-1.9L3.7 9.2c-1.4.5-1.4 2.4 0 2.9l3.9 1.3 1.5 4.7c.4 1.2 1.9 1.6 2.8.7l2.2-2.1 4.3 3.2c1 .8 2.4.2 2.7-1.1l3.7-14.1Z"
                            fill="currentColor"
                            opacity="0.95"
                          />
                          <path
                            d="M9.1 13.1 18.5 6.9c.2-.1.4.2.2.4l-7.8 7.6c-.3.3-.5.7-.6 1.1l-.3 2.4c0 .3-.5.4-.6.1l-1.2-4.1c-.2-.7.1-1.4.8-1.8Z"
                            fill="currentColor"
                          />
                        </svg>
                        <span>База поставщиков</span>
                      </a>
                    </Button>
                  </div>
                ) : null}
              </div>
            )}
          </div>
        </div>

        {/* Main Grid: Continue & Boost */}
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6 flex-1 min-h-0">
          {/* Left: Continue Learning */}
          <div className="h-full">
            {/* У ContinueCard свой запрос и свой индикатор: если ждать сводку,
                блок появлялся вторым скелетом и «догонял» страницу. */}
            <ContinueCard />
          </div>

          {/* Right: реквизиты для счетов на рекламу и расчёта бюджета */}
          <div className="h-full">
            <div className="relative flex h-full flex-col overflow-hidden rounded-[28px] border border-zinc-200 bg-white/70 p-6 shadow-2xl shadow-zinc-950/10 sm:p-10">
              <div className="space-y-3 text-[13px] leading-relaxed text-zinc-700">
                <p>
                  Для выставления счетов на оплату рекламы используйте почту{" "}
                  <a href="mailto:OfisKT@yandex.ru" className="font-semibold text-[#284e13] underline decoration-[#284e13]/30 underline-offset-2 hover:decoration-[#284e13]">OfisKT@yandex.ru</a>.
                </p>
                <p className="text-zinc-500">В письме необходимо указать:<br />— ИНН<br />— сумму для оплаты рекламы</p>
                <p>После получения данных отдел финансов подготовит и отправит счет на оплату.</p>
                <p>
                  По вопросам расчёта рекламного бюджета на следующий месяц и анализа текущего месяца (если была оплата рекламы) используйте почту{" "}
                  <a href="mailto:ukfranchise@yandex.ru" className="font-semibold text-[#284e13] underline decoration-[#284e13]/30 underline-offset-2 hover:decoration-[#284e13]">ukfranchise@yandex.ru</a>.
                </p>
                <p className="font-bold text-zinc-800">Просим направлять запросы до 25 числа каждого месяца.</p>
              </div>
            </div>
          </div>
        </div>

        {/* Bottom Task Bar (Minimal) */}
        <div className="mt-8 flex flex-col gap-3 border-t border-zinc-200 pt-6">
          {activeAssignments.length > 0 && (
            <>
              <div className="flex items-center gap-2">
                <span className="text-[10px] font-black text-zinc-600 uppercase tracking-widest">
                  Задач в работе: {activeAssignments.length}
                </span>
              </div>
              {/* Сами задания: счётчик без списка вёл в общий каталог, и ученик
                  не мог узнать, что именно ему назначили. */}
              <ul className="flex flex-col gap-1.5">
                {activeAssignments.slice(0, 3).map((task) => {
                  const deadline = task.deadline ? new Date(task.deadline) : null;
                  const overdue = Boolean(deadline && deadline.getTime() < Date.now());
                  const label = task.title || (task.type === "module" ? "Назначенный модуль" : "Назначенный навык");
                  return (
                    <li key={task.id} className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs">
                      {task.href ? (
                        <Link href={task.href} className="font-semibold text-zinc-700 hover:text-[#284e13] hover:underline">
                          {label}
                        </Link>
                      ) : (
                        <span className="font-semibold text-zinc-700">{label}</span>
                      )}
                      {deadline && (
                        <span className={overdue ? "text-red-600" : "text-zinc-500"}>
                          {overdue ? "просрочено до " : "до "}
                          {deadline.toLocaleDateString("ru-RU", { day: "2-digit", month: "2-digit", year: "numeric" })}
                        </span>
                      )}
                    </li>
                  );
                })}
                {activeAssignments.length > 3 && (
                  <li className="text-xs text-zinc-500">и ещё {activeAssignments.length - 3}</li>
                )}
              </ul>
            </>
          )}
          {activeAssignments.length === 0 && (
            <div className="flex items-center gap-6">
              <Link href="/modules" className="flex items-center gap-2 group">
                <span className="text-[10px] font-black text-zinc-600 uppercase tracking-widest group-hover:text-[#284e13] transition-colors">
                  Каталог модулей
                </span>
                <span className="text-[#fe9900] text-xs">→</span>
              </Link>
            </div>
          )}
        </div>
      </div>
    </AppShell>
  );
}
