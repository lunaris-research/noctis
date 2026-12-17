SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
GO

-- One row: every fill up to completed_at (minus the margin) was asked for and saved.
CREATE TABLE fill_catch_up
(
    fill_catch_up_id TINYINT   NOT NULL CONSTRAINT df_fill_catch_up_id DEFAULT 1,
    completed_at     DATETIME2 NOT NULL,
    CONSTRAINT pk_fill_catch_up PRIMARY KEY (fill_catch_up_id),
    CONSTRAINT ck_fill_catch_up_one_row CHECK (fill_catch_up_id = 1)
);
GO

GRANT INSERT, UPDATE ON dbo.fill_catch_up TO bot_role;
GRANT SELECT ON dbo.fill_catch_up (fill_catch_up_id, completed_at) TO claude_reader_role;
GO
