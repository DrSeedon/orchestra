# История источников: Git вместо папок-свалок

Полный снимок до очистки: `66658713104ff865d8a051bc9bea92f1dc21b5d8`. Коммит достижим из main и содержит прежние workers,
archive, guides, artifacts. ```bash
git grep -n -i -F '<точный якорь>' 66658713104ff865d8a051bc9bea92f1dc21b5d8 -- .orchestra/workers .orchestra/archive .orchestra/guides .orchestra/artifacts
git show 66658713104ff865d8a051bc9bea92f1dc21b5d8:.orchestra/archive/<file>
```

Это адреса исходников, не действующие инструкции или правила ведения KB.
