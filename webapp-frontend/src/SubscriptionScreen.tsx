import { Button } from "@telegram-apps/telegram-ui";
import { useEffect, useState } from "react";

import { fetchSubscription, paySubscription, type SubscriptionResponse } from "./api";
import { openExternalLink } from "./telegramLinks";
import { useBackButton } from "./useBackButton";
import { Icon } from "./Icon";
import { CourseOffer } from "./CourseOffer";

type Props = { initDataRaw: string } & (
  | { onBack: () => void; onAccess?: never }
  | { onAccess: () => void; onBack?: never }
);

type ScreenState =
  | { phase: "loading" }
  | { phase: "error"; message: string }
  | { phase: "ready"; subscription: SubscriptionResponse };

export const OFERTA_URL = "/api/oferta.pdf";

// openExternalLink вынесен в telegramLinks.ts (его же использует экспорт CSV, #224).
export { openExternalLink };

/** onBack возвращает в профиль или закрывает платёжный экран.
 * При первом входе onAccess заново проверяет шаг регистрации на сервере. */
export function SubscriptionScreen({ initDataRaw, onBack, onAccess }: Props) {
  // Telegram BackButton вместо/вместе с «← Назад» (#224): тот же обработчик, что у видимой кнопки.
  useBackButton(() => onBack?.(), [onBack], !!onBack);
  const [attempt, setAttempt] = useState(0);
  const [state, setState] = useState<ScreenState>({ phase: "loading" });
  const [paying, setPaying] = useState(false);
  const [payError, setPayError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    async function load() {
      try {
        const subscription = await fetchSubscription(initDataRaw);
        if (!cancelled) {
          setState({ phase: "ready", subscription });
        }
      } catch (error) {
        if (!cancelled) {
          setState({ phase: "error", message: error instanceof Error ? error.message : String(error) });
        }
      }
    }
    void load();
    return () => {
      cancelled = true;
    };
  }, [initDataRaw, attempt]);

  async function handlePay() {
    setPayError(null);
    setPaying(true);
    try {
      const { payment_url: paymentUrl } = await paySubscription(initDataRaw);
      openExternalLink(paymentUrl);
    } catch (error) {
      setPayError(error instanceof Error ? error.message : String(error));
    } finally {
      setPaying(false);
    }
  }

  if (state.phase === "loading") {
    return (
      <div>
        {onBack && <Button mode="outline" size="s" onClick={onBack}>← Профиль</Button>}
        <p className="screen-message">Загружаю подписку…</p>
      </div>
    );
  }
  if (state.phase === "error") {
    return (
      <div>
        {onBack && <Button mode="outline" size="s" onClick={onBack}>← Профиль</Button>}
        <p className="screen-message">Не удалось загрузить подписку: {state.message}</p>
        <button type="button" className="vs-secondary" onClick={() => {
          setState({ phase: "loading" });
          setAttempt((value) => value + 1);
        }}>Повторить</button>
      </div>
    );
  }

  const { subscription } = state;
  if (subscription.retained_access) {
    return (
      <main>
        {onBack && <Button mode="outline" size="s" onClick={onBack}>← Профиль</Button>}
        <h1 className="plan-title">Бесплатный доступ</h1>
        <div className="profile-card">
          <p>Спасибо, что тренируешься с Турникмэном. За тобой сохранён полный доступ без ограничения срока.</p>
          <p>Продлевать его не нужно. Если раньше оформлял автопродление, проверь его в Telegram.</p>
        </div>
      </main>
    );
  }
  if (subscription.paid_course) {
    return (
      <div>
        {onBack && <Button mode="outline" size="s" onClick={onBack}>← Профиль</Button>}
        <CourseOffer
          initDataRaw={initDataRaw}
          initial={subscription}
          onAccess={onAccess}
        />
      </div>
    );
  }
  if (onAccess) {
    return <button type="button" className="vs-secondary" onClick={onAccess}>Обновить доступ</button>;
  }
  if (subscription.price_rub === null) {
    return (
      <main>
        <Button mode="outline" size="s" onClick={onBack}>← Профиль</Button>
        <h1 className="plan-title">Подписка</h1>
        <div className="profile-card">
          <p>{subscription.status_label ?? "Статус подписки недоступен."}</p>
          <p>{subscription.pricing_text_html}</p>
        </div>
      </main>
    );
  }
  return (
    <div>
      <Button mode="outline" size="s" onClick={onBack}>
        ← Профиль
      </Button>
      <p className="plan-title">Подписка</p>

      <div className="profile-card">
        <p className="section-title">Статус</p>
        <p>{subscription.status_label ?? "Статус подписки недоступен."}</p>
        {subscription.robokassa_available ? (
          <Button mode="filled" size="m" stretched onClick={() => void handlePay()} loading={paying}>
            <Icon name="card" size={18} className="vp-icon-lead" />Оплатить {subscription.price_rub} ₽ / {subscription.days} дн.
          </Button>
        ) : (
          <p className="screen-message">Оплата картой временно недоступна.</p>
        )}
        {payError && <p className="screen-message">Не удалось создать ссылку на оплату: {payError}</p>}
        <div className="pricing-text" dangerouslySetInnerHTML={{ __html: subscription.pricing_text_html }} />
        <Button
          mode="outline"
          size="m"
          stretched
          onClick={() => openExternalLink(new URL(OFERTA_URL, window.location.origin).toString())}
        >
          <Icon name="file" size={18} className="vp-icon-lead" />Открыть текст оферты
        </Button>
      </div>
    </div>
  );
}
