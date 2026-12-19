SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
GO

-- One batch, so the THROW stops it before anything changes.
IF EXISTS (SELECT 1 FROM audit_failures f JOIN audit_log l ON l.audit_id = f.audit_id
           WHERE f.kind = 'eod_position_open' AND l.[status] = 'fail' AND l.resolved_at IS NULL)
    THROW 50000, 'Resolve the open eod_position_open audit failures before migration 023: they have no position.', 1;

ALTER TABLE audit_failures ADD
    position_id INT NULL
        CONSTRAINT fk_audit_failures_position_id FOREIGN KEY REFERENCES positions (position_id);

EXEC ('ALTER TABLE audit_failures ADD CONSTRAINT ck_audit_failures_position CHECK (
    position_id IS NULL OR kind = ''eod_position_open''
);
GRANT SELECT ON dbo.audit_failures (position_id) TO claude_reader_role;');
GO
