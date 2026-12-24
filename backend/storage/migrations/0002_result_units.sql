-- 冻结每个输入的已选单元，包含未生成差异证据的单元。
CREATE TABLE IF NOT EXISTS result_units (
    result_id TEXT NOT NULL REFERENCES results(result_id),
    input_id TEXT NOT NULL REFERENCES job_inputs(input_id),
    unit_index INTEGER NOT NULL CHECK (unit_index >= 1),
    extraction_id TEXT NOT NULL REFERENCES extractions(extraction_id),
    PRIMARY KEY (result_id, input_id, unit_index)
);
