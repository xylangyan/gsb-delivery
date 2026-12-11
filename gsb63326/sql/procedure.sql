-- Demonstration stored procedure for GSB1109-PERSONAL-63326.
-- The first result set is the detail stream; the second is this batch's control.
DROP PROCEDURE IF EXISTS reconcile_demo;
DELIMITER //
CREATE PROCEDURE reconcile_demo(IN p_batch_key VARCHAR(64), IN p_control_total INT)
BEGIN
    SELECT line_no, row_key, amount
      FROM reconcile_staging_source
     WHERE batch_key = p_batch_key
     ORDER BY line_no;
    SELECT p_batch_key AS batch_key,
           'PO-SHARED' AS display_batch_no,
           p_control_total AS control_total,
           (SELECT COUNT(*) FROM reconcile_staging_source WHERE batch_key = p_batch_key)
             AS detail_count,
           1 AS complete;
END //
DELIMITER ;
