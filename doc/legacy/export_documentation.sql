-- Eksport dbo.Documentation ze starej bazy [App] do JSON dla: python manage.py import_legacy_docs
--
-- Uruchom z PowerShella (sqlcmd tnie długi JSON na wiersze – import sam je skleja):
--   sqlcmd -S <SERWER> -d App -E -y 0 -h -1 -f o:65001 -i export_documentation.sql -o documentation.json
--
-- Alternatywnie w SSMS: wynik to jeden link w siatce; kliknij go i zapisz otwarty dokument jako documentation.json
-- (siatka może uciąć bardzo długi wynik – wtedy użyj sqlcmd).

SET NOCOUNT ON;

SELECT
    d.ID,
    d.Product_Family,
    d.Product_Name,
    d.Phase,
    d.UserAdded,
    d.Date_add,
    d.UserModify,
    d.Date_Modify,
    d.Path,
    p.Name         AS Plant,
    dep.Department AS Department
FROM dbo.Documentation d
LEFT JOIN dbo.Plant p        ON p.ID = d.PlantID
LEFT JOIN dbo.Department dep ON dep.ID = d.DepartmentID
ORDER BY d.ID
FOR JSON PATH, INCLUDE_NULL_VALUES;


-- Loginy do uzupełnienia w users_map.csv (uruchom osobno, wynik nie trafia do JSON):
-- SELECT login, COUNT(*) AS dokumentow FROM (
--     SELECT LTRIM(RTRIM(UserAdded)) AS login FROM dbo.Documentation
--     UNION ALL
--     SELECT LTRIM(RTRIM(UserModify)) FROM dbo.Documentation
-- ) u WHERE login IS NOT NULL AND login <> '' GROUP BY login ORDER BY login;
