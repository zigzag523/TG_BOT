-- is_default=1: себестоимость подставлена общей настройкой; конкретная (по товару/сделке) её перекрывает.
ALTER TABLE profit_records ADD COLUMN is_default INTEGER NOT NULL DEFAULT 0 CHECK (is_default IN (0, 1));
