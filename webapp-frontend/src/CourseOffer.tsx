import { invoice, openTelegramLink } from "@telegram-apps/sdk";
import { useEffect, useState } from "react";

import { createStarsInvoice, fetchSubscription, type SubscriptionResponse } from "./api";
import { getWebApp } from "./telegramPlatform";
import "./courseOffer.css";

type Props = {
  initDataRaw: string;
  initial: SubscriptionResponse;
  onAccess?: () => void;
};

type Phase = "ready" | "invoice" | "checking" | "pending" | "confirmed";

// Если 14 дней уже прошли, срок идёт, но has_access останется false до замера.
function hasCourse(subscription: SubscriptionResponse) {
  return subscription.has_access || !!subscription.activation_deadline_at ||
    (subscription.baseline_required && subscription.status === "active");
}

function isNewAccess(previous: SubscriptionResponse, updated: SubscriptionResponse) {
  return hasCourse(updated) && (!hasCourse(previous) || previous.expires_at !== updated.expires_at);
}

async function openStarsInvoice(url: string) {
  // На iOS и Android события invoice_closed могут приходить только в шину SDK.
  if (invoice.open.isAvailable()) {
    return invoice.open(url, "url");
  }
  const webApp = getWebApp();
  if (!webApp?.openInvoice) {
    throw new Error("Обнови Telegram или открой счёт в чате с ботом.");
  }
  return new Promise<string>((resolve) => webApp.openInvoice!(url, resolve));
}

function openBot(url: string) {
  if (openTelegramLink.isAvailable()) {
    openTelegramLink(url);
  } else if (getWebApp()?.openTelegramLink) {
    getWebApp()?.openTelegramLink?.(url);
  } else {
    window.open(url, "_blank", "noopener");
  }
}

export function CourseOffer({ initDataRaw, initial, onAccess }: Props) {
  const [subscription, setSubscription] = useState(initial);
  const [methodsOpen, setMethodsOpen] = useState(false);
  const [phase, setPhase] = useState<Phase>("ready");
  const [message, setMessage] = useState("");
  const [refreshing, setRefreshing] = useState(false);
  const firstPurchase = subscription.first_pass_eligible ??
    (subscription.baseline_required && subscription.status !== "expired");
  const returning = subscription.returning_member && subscription.can_purchase;
  const granted = hasCourse(subscription);
  const busy = refreshing || phase === "invoice" || phase === "checking";
  const botUrl = subscription.bot_url;

  // Telegram сообщает о закрытии счёта. Права меняются только после записи платежа сервером.
  useEffect(() => {
    if (phase !== "checking") return;
    let cancelled = false;
    let timeout: number;
    const delays = [1000, 2000, 4000, 8000];
    async function reconcile(attempt: number) {
      try {
        const updated = await fetchSubscription(initDataRaw);
        if (cancelled) return;
        if (isNewAccess(subscription, updated)) {
          setSubscription(updated);
          setPhase("confirmed");
          onAccess?.();
          return;
        }
      } catch {
        // Ответ может потеряться после оплаты. Повторяем только чтение статуса.
      }
      if (cancelled) return;
      if (attempt < delays.length) {
        timeout = window.setTimeout(() => void reconcile(attempt + 1), delays[attempt]);
      } else {
        setPhase("pending");
      }
    }
    void reconcile(0);
    return () => {
      cancelled = true;
      window.clearTimeout(timeout);
    };
  }, [phase, initDataRaw, subscription, onAccess]);

  async function pay() {
    setMessage("");
    setPhase("invoice");
    let paymentUrl: string;
    try {
      paymentUrl = (await createStarsInvoice(initDataRaw)).payment_url;
    } catch {
      setMessage("Не удалось создать счёт. Проверь доступ или перейди в чат с ботом.");
      setPhase("ready");
      return;
    }
    try {
      const status = await openStarsInvoice(paymentUrl);
      if (status === "paid" || status === "pending") {
        setPhase("checking");
        return;
      }
      if (status === "cancelled") {
        setMessage("Счёт закрыт.");
        setPhase("ready");
        return;
      }
      setMessage("Telegram не подтвердил оплату. Проверь историю Stars.");
    } catch {
      setMessage("Не удалось узнать результат оплаты. Проверь историю Stars или напиши в поддержку.");
    }
    setPhase("pending");
  }

  async function refresh() {
    setMessage("");
    setRefreshing(true);
    try {
      const updated = await fetchSubscription(initDataRaw);
      setSubscription(updated);
      if (hasCourse(updated)) onAccess?.();
      if (isNewAccess(subscription, updated)) {
        setPhase("confirmed");
        return;
      }
      setMessage(updated.has_access ? "Срок доступа пока не изменился." : "Доступ пока не подтверждён.");
    } catch {
      setMessage("Не удалось проверить доступ. Попробуй ещё раз.");
    } finally {
      setRefreshing(false);
    }
  }

  return (
    <main className="course-offer">
      <h1 className="plan-title">{firstPurchase ? "Месяц подтягиваний" : "Подписка"}</h1>
      {!firstPurchase && (
        <div className="profile-card">
          <h2 className="section-title">Статус</h2>
          <p>{subscription.status_label}</p>
        </div>
      )}
      <div className="profile-card">
        {onAccess && granted ? (
          <button type="button" className="vs-primary" onClick={onAccess}>
            {firstPurchase ? "Перейти к замеру" : "Продолжить"}
          </button>
        ) : (
          <>
            {firstPurchase && !subscription.payment_pending && (
              <p>Первое подтягивание или ещё один чистый повтор? Два занятия в неделю. Отмечай подходы, а Турникмэн подберёт нагрузку на следующий раз. Можно начать с резиной.</p>
            )}
            {returning && !firstPurchase && (
              <p>Твоя история сохранена. Не нужно сразу повторять рекорд. Начни с посильного подхода и отмечай, как возвращается сила.</p>
            )}
            {subscription.payment_pending ? (
              <p>Есть незавершённый заказ. Если деньги списаны, не плати повторно. Проверь доступ через 10 минут. Если он не появился, напиши в поддержку.</p>
            ) : !subscription.can_purchase && !granted && <p>Покупка временно недоступна.</p>}
            {subscription.can_purchase && subscription.price_stars != null && phase !== "confirmed" && (
              <>
                <p className="course-price">{subscription.days} дней тренировок</p>
                <p>{firstPurchase
                  ? "На первый замер есть 14 дней. С него начнутся 30 дней тренировок. Если отложишь замер дольше, отсчёт начнётся автоматически."
                  : subscription.has_access
                    ? "Новые дни добавятся к текущему сроку доступа."
                    : subscription.baseline_required
                      ? "Срок начнётся сразу после оплаты. Для первой тренировки нужен замер."
                      : "Доступ откроется сразу после оплаты."}</p>
                <p className="hint">Один платёж без автопродления. Продление вручную на 30 дней.</p>
                {!methodsOpen && (
                  <button type="button" className="vs-secondary" onClick={() => setMethodsOpen(true)}>
                    Условия оплаты
                  </button>
                )}
                {methodsOpen && subscription.course_offer_url && subscription.course_privacy_url && (
                  <p className="hint">
                    Продавец — {subscription.course_seller}.{" "}
                    <a href={subscription.course_offer_url} target="_blank" rel="noopener noreferrer">Оферта и возврат</a>
                    {" · "}
                    <a href={subscription.course_privacy_url} target="_blank" rel="noopener noreferrer">Обработка данных</a>
                  </p>
                )}
                {methodsOpen && phase !== "pending" && (
                  <button type="button" className="vs-primary" disabled={busy} onClick={() => void pay()}>
                    {firstPurchase || returning ? "Купить" : "Продлить"} за {subscription.price_stars} ⭐
                  </button>
                )}
              </>
            )}
          </>
        )}
        <div role="status">
          {phase === "checking" && <p>Проверяем оплату…</p>}
          {phase === "pending" && <p>Ждём подтверждения. Если Stars списаны, проверь доступ чуть позже. Повторно платить не нужно.</p>}
          {phase === "confirmed" && <p>Доступ подтверждён.</p>}
          {message && <p>{message}</p>}
        </div>
        {phase !== "confirmed" && (
          <button type="button" className="vs-secondary" disabled={busy} onClick={() => void refresh()}>
            Проверить доступ
          </button>
        )}
      </div>
      {botUrl ? (
        <>
          {subscription.can_apply_grant && subscription.can_purchase && !granted &&
            !subscription.payment_pending && phase === "ready" && !busy && (
            <button type="button" className="vs-plain" onClick={() => openBot(botUrl + "?start=grant")}>
              Подать заявку на грант
            </button>
          )}
          {subscription.sales_timezone && (
            <p className="hint">
              Предложения и напоминания {subscription.sales_messages_enabled ? "включены" : "выключены"}.
              {" "}До трёх за семь дней с 10 до 20 часов. Часовой пояс — {subscription.sales_timezone}.
            </p>
          )}
          <button type="button" className="vs-plain" onClick={() => openBot(botUrl + "?start=offers")}>
            Настроить сообщения в боте
          </button>
          <button type="button" className="vs-plain" onClick={() => openBot(botUrl + "?start=support")}>
            Помощь с оплатой · /paysupport
          </button>
        </>
      ) : <p className="hint">В боте /offers управляет сообщениями, /paysupport открывает помощь с оплатой.</p>}
    </main>
  );
}
