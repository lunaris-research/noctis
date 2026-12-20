SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
GO

UPDATE watchlist_history SET [source] = 'screener' WHERE [source] NOT IN ('screener', 'popular', 'rejected');
GO

ALTER TABLE watchlist_history ADD
    price           DECIMAL(19,4) NULL,
    gain_pct        DECIMAL(19,4) NULL,
    relative_volume DECIMAL(19,4) NULL,
    float_shares    BIGINT        NULL,
    rejected_by     NVARCHAR(20)  NULL;
GO

ALTER TABLE watchlist_history ADD
    CONSTRAINT ck_watchlist_history_source CHECK ([source] IN ('screener', 'popular', 'rejected')),
    CONSTRAINT ck_watchlist_history_rejected_by CHECK (
        ([source] = 'rejected' AND rejected_by IS NOT NULL
            AND rejected_by IN ('price', 'change', 'relative_volume', 'float', 'lookup_failed', 'out_of_time'))
        OR ([source] <> 'rejected' AND rejected_by IS NULL));
GO

GRANT SELECT ON dbo.watchlist_history (price, gain_pct, relative_volume, float_shares, rejected_by)
    TO claude_reader_role;
GO
