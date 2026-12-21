-- Устойчивые фоновые задания Mini App.
-- Задания переживают рестарт процесса: после аварийного завершения запись остаётся
-- в состоянии running и при следующем старте помечается как interrupted. Неизвестный
-- результат торговой мутации НЕ означает «не выполнено»: повтор должен начинаться
-- со сверки реального состояния Playerok, а не с автоматического повтора.
CREATE TABLE IF NOT EXISTS miniapp_jobs (
    job_id          TEXT PRIMARY KEY,
    telegram_id     INTEGER NOT NULL,
    user_id         INTEGER,
    connection_id   INTEGER,
    action          TEXT NOT NULL,
    status          TEXT NOT NULL,                       -- running|succeeded|failed|cancelled|interrupted
    progress        INTEGER NOT NULL DEFAULT 0,
    result_json     TEXT,
    error_code      TEXT,
    idempotency_key TEXT NOT NULL DEFAULT '',
    lease_until     TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_miniapp_jobs_user_created
    ON miniapp_jobs(telegram_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_miniapp_jobs_status
    ON miniapp_jobs(status, lease_until);

-- Один idempotency key на пользователя и действие: повтор запроса возвращает то же задание.
CREATE UNIQUE INDEX IF NOT EXISTS idx_miniapp_jobs_idempotency
    ON miniapp_jobs(telegram_id, action, idempotency_key)
    WHERE idempotency_key <> '';
