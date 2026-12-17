SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
GO

ALTER TABLE positions ADD
    closing_started_at DATETIME2    NULL,
    closing_reason     NVARCHAR(50) NULL
        CONSTRAINT ck_positions_closing_reason CHECK (closing_reason IN
            ('signal', 'take_profit', 'stop_loss', 'end_of_day', 'kill_switch', 'manual', 'liquidation')),
    closing_signal_id  INT          NULL
        CONSTRAINT fk_positions_closing_signal_id FOREIGN KEY REFERENCES signals (signal_id);
GO

ALTER TABLE positions ADD CONSTRAINT ck_positions_closing CHECK (
    (closing_started_at IS NULL     AND closing_reason IS NULL AND closing_signal_id IS NULL) OR
    (closing_started_at IS NOT NULL AND closing_reason IS NOT NULL)
);
GO

GRANT SELECT ON dbo.positions (closing_started_at, closing_reason, closing_signal_id) TO claude_reader_role;
GO
