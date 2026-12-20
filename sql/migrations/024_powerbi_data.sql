SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
GO

ALTER TABLE signals ADD
    label_entry_price DECIMAL(19,4) NULL,
    label_exit_price  DECIMAL(19,4) NULL,
    label_exit_at     DATETIME2     NULL,
    label_quantity    INT           NULL
        CONSTRAINT ck_signals_label_quantity CHECK (label_quantity > 0);
GO

ALTER TABLE signals ADD CONSTRAINT ck_signals_label_trade CHECK (
    (label_entry_price IS NULL AND label_exit_price IS NULL AND label_exit_at IS NULL AND label_quantity IS NULL)
    OR (label_entry_price IS NOT NULL AND label_exit_price IS NOT NULL AND label_exit_at IS NOT NULL
        AND label_quantity IS NOT NULL AND label_pnl IS NOT NULL)
);
GO

GRANT UPDATE ON dbo.signals (label_entry_price, label_exit_price, label_exit_at, label_quantity) TO bot_role;
GRANT SELECT ON dbo.signals (label_entry_price, label_exit_price, label_exit_at, label_quantity)
    TO claude_reader_role;
GO

ALTER TABLE audit_log ADD alpaca_equity DECIMAL(19,4) NULL;
GO

ALTER TABLE orders ADD
    settled_from NVARCHAR(25) NULL
        CONSTRAINT ck_orders_settled_from CHECK (settled_from IN ('submitting', 'unknown'));
GO

GRANT SELECT ON dbo.orders (settled_from) TO claude_reader_role;
GO

CREATE TRIGGER trg_tickers_fill_override ON tickers
AFTER UPDATE
AS
BEGIN
    SET NOCOUNT ON;
    IF NOT UPDATE(fill_override) RETURN;

    INSERT INTO bot_events (event_type, details)
    SELECT 'fill_override_changed',
           CONCAT(i.ticker, ' fill override changed from ', COALESCE(CAST(d.fill_override AS NVARCHAR(1)), 'NULL'),
                  ' to ', COALESCE(CAST(i.fill_override AS NVARCHAR(1)), 'NULL'))
    FROM inserted i
    JOIN deleted d ON d.ticker_id = i.ticker_id
    WHERE EXISTS (SELECT i.fill_override EXCEPT SELECT d.fill_override);
END;
GO
