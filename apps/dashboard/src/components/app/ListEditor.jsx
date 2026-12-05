import { Plus, Trash2 } from "lucide-react";
import { DAY_NAMES } from "@/lib/core/time";

export default function ListEditor({ items = [], onChange, fields, addLabel = "إضافة", emptyLabel = "مفيش عناصر بعد" }) {
  const rows = Array.isArray(items) ? items : [];

  const update = (index, key, value) => {
    const next = rows.map((row, i) => (i === index ? { ...row, [key]: value } : row));
    onChange(next);
  };

  const add = () => {
    const blank = {};
    fields.forEach((f) => {
      blank[f.key] = f.type === "number" ? 0 : f.type === "day" ? 0 : "";
    });
    blank.id = `row-${Date.now()}`;
    onChange([...rows, blank]);
  };

  const remove = (index) => onChange(rows.filter((_, i) => i !== index));

  return (
    <div className="space-y-2">
      {rows.length === 0 && <div className="rounded-xl bg-black/[0.02] px-3 py-4 text-center text-[12px] text-muted-foreground">{emptyLabel}</div>}
      {rows.map((row, index) => (
        <div key={row.id || index} className="flex flex-wrap items-center gap-2">
          {fields.map((field) => (
            <div key={field.key} className="min-w-0 flex-1">
              {field.type === "day" ? (
                <select
                  value={Number(row[field.key] ?? 0)}
                  onChange={(e) => update(index, field.key, Number(e.target.value))}
                  className="w-full rounded-lg border border-black/10 bg-white px-2.5 py-2 text-[12.5px]"
                >
                  {DAY_NAMES.map((day, i) => (
                    <option key={day} value={i}>
                      {day}
                    </option>
                  ))}
                </select>
              ) : (
                <input
                  type={field.type === "number" ? "number" : field.type === "time" ? "time" : "text"}
                  value={row[field.key] ?? ""}
                  placeholder={field.placeholder}
                  onChange={(e) =>
                    update(index, field.key, field.type === "number" ? Number(e.target.value) : e.target.value)
                  }
                  className="w-full rounded-lg border border-black/10 bg-white px-2.5 py-2 text-[12.5px] outline-none focus:border-brand/40"
                />
              )}
            </div>
          ))}
          <button
            type="button"
            onClick={() => remove(index)}
            className="grid h-8 w-8 place-items-center rounded-lg text-muted-foreground hover:bg-red-50 hover:text-red-600"
          >
            <Trash2 className="h-4 w-4" />
          </button>
        </div>
      ))}
      <button
        type="button"
        onClick={add}
        className="inline-flex items-center gap-1.5 rounded-full border border-black/10 px-3 py-1.5 text-[12px] text-foreground/70 hover:bg-black/[0.03]"
      >
        <Plus className="h-3.5 w-3.5" />
        {addLabel}
      </button>
    </div>
  );
}