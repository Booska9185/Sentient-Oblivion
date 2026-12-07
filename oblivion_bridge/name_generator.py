"""Deterministic, repeat-free lore name generator for generic Oblivion NPCs.

Generic NPCs (e.g., "Imperial Watch", "Bandit", "Guard", "Beggar", "Legion
Forester", "Marauder") receive stable, race-authentic Elder Scrolls names keyed
by their reference FormID and persisted in SQLite + co-save. We deliberately
keep these names in the bridge/subtitle/memory layer rather than mutating
Oblivion's shared base TESNPC forms (which would rename every guard at once).

No two NPCs ever share a name: ``NameBook`` gives each full name, first name and
family name to one NPC only, and never hands out a canon character's name or
family name (2026-11-30: three Imperial Watch guards were all "Hlervu", a canon
Oblivion family, because the live path never passed the names already in use).
"""
from __future__ import annotations

import hashlib
import re
from typing import Iterable, Mapping

GENERIC_PATTERNS = (
    re.compile(r"\b(guard|watch|watchman|soldier|legion|forester|archer|battlemage|jailor|warden)\b", re.I),
    re.compile(r"\b(bandit|marauder|highwayman|brigand|smuggler|pirate|assassin|thief|rogue|cutthroat)\b", re.I),
    re.compile(r"\b(necromancer|conjurer|warlock|cultist|mythic dawn|acolyte|adept|apprentice|mage|monk|priest)\b", re.I),
    re.compile(r"\b(vampire|beggar|citizen|villager|farmer|peasant|hunter|adventurer|mercenary|gladiator|combatant)\b", re.I),
    re.compile(r"\b(knight of order|golden saint|dark seducer|zealot|heretic|grummite|dremora|xivilai|goblin)\b", re.I),
)

# Hand-picked names, tried first. None of them is the name or family name of an Oblivion canon NPC
# (tests/test_oblivion_bridge.py checks this against Data/esm_npc_canon.json).
_RACE_NAMES: dict[str, dict[str, tuple[tuple[str, ...], tuple[str, ...]]]] = {
    "imperial": {
        "male": (
            ("Cassius", "Marcus", "Titus", "Lucius", "Valerius", "Aurelius", "Quintus", "Gaius", "Decimus", "Flavius", "Rufus", "Severus", "Julian", "Marius", "Corvus", "Varro"),
            ("Artorius", "Ceno", "Caro", "Flavonius", "Calvus", "Domitius", "Maro", "Platorius", "Gratian", "Licinius", "Tullius", "Pomponius", "Valga", "Varian", "Vici", "Vinius"),
        ),
        "female": (
            ("Alessia", "Caelia", "Flavia", "Julia", "Livia", "Marcia", "Octavia", "Sabina", "Tullia", "Valeria", "Aurelia", "Camilla", "Drusilla", "Helena", "Lucia", "Portia"),
            ("Artorius", "Ceno", "Caro", "Flavonius", "Maro", "Platorius", "Domitius", "Tullius", "Gratian", "Valga", "Varian", "Vici", "Vinius", "Vitellius", "Licinius", "Pomponius"),
        ),
    },
    "breton": {
        "male": (
            ("Alain", "Benoit", "Cedric", "Damien", "Etienne", "Francois", "Gaston", "Henri", "Jean", "Laurent", "Marcel", "Nicolas", "Olivier", "Pascal", "Remy", "Tristan"),
            ("Bielle", "Chastain", "Delacroix", "Dumont", "Gane", "Jardine", "Lacroix", "Beauclair", "Corbinne", "Fontaine", "Marchand", "Nantelle", "Sauveur", "Valmont", "Vero", "Weynon"),
        ),
        "female": (
            ("Adele", "Brigitte", "Camille", "Colette", "Delphine", "Elise", "Genevieve", "Helene", "Isabelle", "Jeanne", "Lisette", "Margaux", "Noelle", "Odette", "Sabine", "Yvette"),
            ("Bielle", "Chastain", "Delacroix", "Dumont", "Gane", "Jardine", "Lacroix", "Beauclair", "Corbinne", "Fontaine", "Marchand", "Nantelle", "Sauveur", "Valmont", "Vero", "Weynon"),
        ),
    },
    "nord": {
        "male": (
            ("Asbjorn", "Bjorn", "Eirik", "Farkas", "Gunnar", "Hakon", "Ivar", "Jorund", "Keld", "Leif", "Olaf", "Ragnar", "Sigurd", "Sten", "Torsten", "Ulfgar"),
            ("Bear-Claw", "Black-Briar", "Cold-Wind", "Frost-Mane", "Elk-Horn", "Iron-Hand", "Long-Stride", "Red-Beard", "Shield-Breaker", "Snow-Shod", "Stone-Fist", "Storm-Blade", "Strong-Arm", "White-Mane", "Wild-Blood", "Wolf-Heart"),
        ),
        "female": (
            ("Astrid", "Brynja", "Eydis", "Freya", "Gerdur", "Helga", "Ingrid", "Jora", "Katla", "Lydia", "Mjoll", "Njada", "Rikke", "Hjordis", "Tova", "Ysolda"),
            ("Bear-Claw", "Cold-Wind", "Frost-Mane", "Elk-Horn", "Iron-Hand", "Long-Stride", "Shield-Maiden", "Snow-Shod", "Stone-Fist", "Storm-Blade", "Strong-Arm", "White-Mane", "Wild-Blood", "Wolf-Heart", "Silver-Blood", "Hearth-Keeper"),
        ),
    },
    "redguard": {
        "male": (
            ("Faruq", "Hassan", "Yusuf", "Darius", "Farid", "Hakim", "Isran", "Jabar", "Kematu", "Malik", "Nazeem", "Omar", "Qadir", "Rashid", "Tariq", "Zahir"),
            ("al-Rihad", "al-Skaven", "al-Sentinel", "at-Taneth", "ben-Tava", "Crownsguard", "Dune-Walker", "Hammer-Born", "Sand-Strider", "Sun-Spear", "of Hegathe", "of Stros M'Kai", "of Elinhir", "of Gilane", "of Bergama", "of Dragonstar"),
        ),
        "female": (
            ("Amina", "Aziza", "Dalia", "Farah", "Hadiya", "Imani", "Jamila", "Karima", "Layla", "Nadia", "Rania", "Saadia", "Samira", "Soraya", "Yasmin", "Zara"),
            ("al-Rihad", "al-Skaven", "al-Sentinel", "at-Taneth", "ben-Tava", "Dune-Walker", "Hammer-Born", "Sand-Strider", "Sun-Spear", "of Hegathe", "of Stros M'Kai", "of Elinhir", "of Gilane", "of Bergama", "of Dragonstar", "of Abah's Landing"),
        ),
    },
    "dark elf": {
        "male": (
            ("Arvel", "Baren", "Daryn", "Ervas", "Faren", "Galdyn", "Hlaren", "Indrel", "Lleran", "Maren", "Nelyn", "Orvas", "Ralyn", "Saryn", "Telyn", "Varon"),
            ("Andarys", "Aran", "Arobar", "Alvethi", "Romori", "Salvas", "Llethri", "Nelas", "Omoril", "Rethan", "Sadri", "Sarethi", "Drolvys", "Telvanni", "Ulen", "Varys"),
        ),
        "female": (
            ("Alvena", "Brelyna", "Dralasa", "Eris", "Farena", "Galyn", "Idronea", "Jenassa", "Karliah", "Llerisa", "Marena", "Nilsine", "Orania", "Rayna", "Seryn", "Velsa"),
            ("Andarys", "Aran", "Arobar", "Alvethi", "Romori", "Salvas", "Llethri", "Nelas", "Omoril", "Rethan", "Sadri", "Sarethi", "Drolvys", "Telvanni", "Ulen", "Varys"),
        ),
    },
    "high elf": {
        "male": (
            ("Aicantar", "Ancano", "Calcelmo", "Caryarel", "Elenwen", "Erandil", "Ilarion", "Lymdrenn", "Malborn", "Nurelion", "Ondolemar", "Palomir", "Rulindil", "Valarion", "Tandil", "Vingalmo"),
            ("Aldmeris", "Alinor", "Auridon", "Cloudrest", "Dusk-born", "Firsthold", "Lillandril", "Shimmerene", "Skywatch", "Star-Gazer", "Sunhold", "of Summerset", "the Elder", "the Scribe", "the Learned", "the Radiant"),
        ),
        "female": (
            ("Aranea", "Aurelinwae", "Ilwyne", "Estormo", "Faralda", "Haelga", "Ilmeni", "Lirielle", "Minette", "Niranye", "Ellariel", "Palaniel", "Quen", "Riel", "Taarie", "Viranwe"),
            ("Aldmeris", "Alinor", "Auridon", "Cloudrest", "Firsthold", "Lillandril", "Shimmerene", "Skywatch", "Star-Gazer", "Sunhold", "of Summerset", "the Graceful", "the Learned", "the Radiant", "the Keen", "the Serene"),
        ),
    },
    "wood elf": {
        "male": (
            ("Aerlin", "Brenfin", "Celdor", "Dunrel", "Elrindir", "Faendal", "Gaerin", "Hingor", "Ithrel", "Jorck", "Kaelen", "Luronk", "Malborn", "Niruin", "Orgnar", "Thaer"),
            ("Arrow-Swift", "Bark-Walker", "Bough-Strider", "Branch-Runner", "Fern-Eye", "Green-Leaf", "Moss-Foot", "Oak-Bow", "Pine-Shadow", "Root-Seeker", "Sylvan", "Thorn-Shot", "Vale-Hunter", "Wild-Bough", "Wood-Stalker", "Yew-String"),
        ),
        "female": (
            ("Anoriath", "Bauril", "Caelia", "Daelin", "Elenor", "Faelin", "Gael", "Haelin", "Ilwen", "Jael", "Kaelia", "Liriel", "Maelis", "Nira", "Oriel", "Taelia"),
            ("Arrow-Swift", "Bark-Walker", "Bough-Strider", "Branch-Runner", "Fern-Eye", "Green-Leaf", "Moss-Foot", "Oak-Bow", "Pine-Shadow", "Root-Seeker", "Sylvan", "Thorn-Shot", "Vale-Hunter", "Wild-Bough", "Wood-Stalker", "Yew-String"),
        ),
    },
    "orc": {
        "male": (
            ("Agronak", "Bagrak", "Burz", "Dushnamub", "Ghorbash", "Grushnag", "Kharag", "Lurog", "Magub", "Moth", "Oglub", "Rogmash", "Shagrol", "Ugor", "Urag", "Yamarz"),
            ("gro-Bagrakh", "gro-Burzag", "gro-Dushnikh", "gro-Bugdul", "gro-Dulgat", "gro-Lag", "gro-Maglash", "gro-Muzgob", "gro-Olfin", "gro-Orkul", "gro-Shadbuk", "gro-Rogbut", "gro-Shub", "gro-Ugdumph", "gro-Yarzol", "gro-Zug"),
        ),
        "female": (
            ("Atub", "Bagrak", "Borgakh", "Bula", "Dura", "Gharol", "Ghorza", "Lash", "Mazoga", "Mog", "Murzol", "Rolfish", "Sharamph", "Shel", "Ugor", "Yatul"),
            ("gra-Bagrakh", "gra-Bugdul", "gra-Dushnikh", "gra-Durbag", "gra-Lugdush", "gra-Lag", "gra-Morbash", "gra-Muzgob", "gra-Olfin", "gra-Orkul", "gra-Shadbuk", "gra-Gulshak", "gra-Shub", "gra-Ugdumph", "gra-Yarzol", "gra-Zug"),
        ),
    },
    "argonian": {
        "male": (
            ("Beem-Ja", "Huk-Lei", "Deekus", "Derkeethus", "Gulum-Ei", "Haj-Ei", "Jaree-Ra", "Madesi", "Neetrenaza", "Mach-Ra", "Ree-Jah", "Scouts-Many-Marshes", "Talen-Jei", "Tal-Wan", "Veezara", "Seeks-Bright-Water"),
            ("Deep-Scale", "Marsh-Strider", "Mud-Runner", "Reed-Bender", "River-Born", "Root-Watcher", "Shadow-Scale", "Silt-Treader", "Swamp-Walker", "Tail-Spinner", "Water-Glider", "Wet-Fang", "Hist-Speaker", "Mist-Chaser", "Bog-Finder", "Still-Pond"),
        ),
        "female": (
            ("Jee-Lan", "Dar-Jee", "Deeja", "From-Deepest-Fathoms", "Keerava", "Meena-Ka", "Marei", "Neeja", "Nee-Rah", "Sees-Many-Stars", "Shahvee", "Tah-Wee", "Wan-Jei", "Ushnar", "Vasha", "Wujeeta"),
            ("Deep-Scale", "Marsh-Strider", "Mud-Runner", "Reed-Bender", "River-Born", "Root-Watcher", "Shadow-Scale", "Silt-Treader", "Swamp-Walker", "Tail-Spinner", "Water-Glider", "Wet-Fang", "Hist-Speaker", "Mist-Chaser", "Bog-Finder", "Still-Pond"),
        ),
    },
    "khajiit": {
        "male": (
            ("Ahkari", "Ak'avir", "Dar'Jee", "Do'rasha", "Ak'zarr", "Dro'vash", "J'datharr", "J'kirr", "Ra'hirr", "Ri'zhan", "J'zargo", "Kharjo", "M'aiq", "Ma'dran", "Ri'saad", "Do'virr"),
            ("the Swift", "the Quiet", "the Clever", "Soft-Paw", "Sand-Runner", "Moon-Born", "Sugar-Tooth", "Night-Eye", "Dune-Stalker", "Warm-Sands", "Whisker-Twitched", "Silk-Claw", "Dusk-Prowler", "Gold-Purse", "Shadow-Tail", "Quick-Claw"),
        ),
        "female": (
            ("Ahji", "Ahkari", "Ahjira", "Dar'zhan", "Dar'Taqto", "Inorra", "J'zin", "Khadija", "Jo'sana", "Ma'tasha", "Ri'saana", "Nisha", "S'nara", "S'rava", "Zhashi", "Zaynabi"),
            ("the Swift", "the Quiet", "the Clever", "Soft-Paw", "Sand-Runner", "Moon-Born", "Sugar-Tooth", "Night-Eye", "Dune-Stalker", "Warm-Sands", "Whisker-Twitched", "Silk-Claw", "Dusk-Prowler", "Gold-Purse", "Shadow-Tail", "Quick-Claw"),
        ),
    },
    "dremora": {
        "male": (
            ("Kynval", "Valkyn", "Markyn", "Dregas", "Hakvar", "Lurzek", "Velehk", "Xarxes", "Malkor", "Zul'kor", "Baelor", "Krazak"),
            ("of the Churl", "of Coldharbour", "of the Deadlands", "Flame-Bound", "Oath-Sworn", "Ash-Blade", "Scourge-Born", "Blood-Sworn"),
        ),
        "female": (
            ("Kynreeve", "Valkyna", "Dregasa", "Kathura", "Velehka", "Malkora"),
            ("of the Deadlands", "Flame-Bound", "Oath-Sworn", "Ash-Blade"),
        ),
    },
}

# Race-styled parts for building new names once the hand-picked ones are taken. Each entry is a tuple of
# patterns; a pattern is a tuple of part lists, one part taken from each and joined. "infix" (optional) adds a
# middle syllable to two-part names for a much larger space when even those run out.
_P = tuple[tuple[tuple[str, ...], ...], ...]
_LATIN_M = ("ius", "ianus", "inus", "ellus", "o", "us", "ian", "illus")
_LATIN_F = ("ia", "iana", "ina", "illa", "ella", "a", "inia")
_IMP_ROOTS = ("Aul", "Caec", "Calv", "Cass", "Dec", "Drus", "Fab", "Fel", "Gall", "Hon", "Jun", "Lic", "Luc", "Marc",
              "Max", "Nerv", "Oct", "Pet", "Pub", "Quint", "Sab", "Sev", "Tib", "Val", "Vib", "Vitr", "Corn", "Aemil")
_DUN_ROOTS = ("Ar", "Bra", "Dal", "Dre", "Ere", "Far", "Gal", "Hla", "Ind", "Lle", "Mal", "Nel", "Ral", "Sar", "Tel",
              "Ul", "Var", "Ves", "Ald", "Gil")
_ALT_ROOTS = ("Aic", "Anc", "Cal", "Car", "Ele", "Fae", "Hal", "Ili", "Lym", "Nur", "Ond", "Pal", "Rul", "Sin", "Tan",
              "Vin", "Ery", "Mor", "Aer", "Tel")
_BOS_ROOTS = ("Ae", "Ba", "Ci", "De", "El", "Fa", "Gla", "Hi", "Id", "Ja", "Ka", "Lu", "Ma", "Ni", "Or", "Tha", "Gwe",
              "Dae", "Bre", "Cel")
_KHA_PRE = ("J'", "Ra'", "Ri'", "Dro'", "Ma'", "S'", "Do'", "Ja'", "Ak'", "Dar'", "Kha'", "M'", "Ahj'")
_KHA_TRAITS = (("the ",), ("Swift", "Quiet", "Clever", "Bold", "Patient", "Lucky", "Wise", "Sly", "Gentle", "Proud", "Lean",
                           "Hungry", "Bright", "Restless", "Sleepy", "Curious", "Kind", "Sharp", "Nimble", "Wary"))
_KHA_COMPOUND = (("Soft", "Sand", "Moon", "Sugar", "Night", "Dune", "Warm", "Silk", "Dusk", "Gold", "Shadow", "Quick",
                  "Whisker", "Star", "Amber", "Velvet"),
                 ("-Paw", "-Runner", "-Born", "-Tooth", "-Eye", "-Stalker", "-Sands", "-Claw", "-Prowler", "-Purse",
                  "-Tail", "-Whisker"))
_ORC_FIRST = ("Ag", "Bag", "Bur", "Dush", "Ghor", "Grush", "Khar", "Lur", "Mag", "Mog", "Og", "Rog", "Shag", "Ug", "Ur",
              "Yam", "Gash", "Mul", "Lug", "Shar")
_ORC_CLAN = (("Bag", "Bur", "Dush", "Gho", "Kha", "La", "Ma", "Muz", "Ol", "Or", "Shad", "Sha", "Shu", "Ugd", "Yar", "Zu",
              "Lug", "Mor", "Gor", "Dur"),
             ("rakh", "ra", "nikh", "th", "sh", "g", "log", "gob", "fin", "kul", "buk", "tur", "b", "umph", "zol",
              "bash", "gash"))
_ARG_SURNAME = (("Deep", "Marsh", "Mud", "Reed", "River", "Root", "Shadow", "Silt", "Swamp", "Tail", "Water", "Wet",
                 "Hist", "Mist", "Bog", "Still", "Quick", "Green", "Moon", "Black", "Warm", "Many"),
                ("-Scale", "-Strider", "-Runner", "-Bender", "-Born", "-Watcher", "-Treader", "-Walker", "-Spinner",
                 "-Glider", "-Fang", "-Speaker", "-Chaser", "-Finder", "-Pond", "-Tongue", "-Claw", "-Tail", "-Eyes"))
_PROC: dict[str, dict[str, _P]] = {
    "imperial": {
        "first_male": ((_IMP_ROOTS, _LATIN_M),),
        "first_female": ((_IMP_ROOTS, _LATIN_F),),
        "surname": ((("Aem", "Anc", "Ant", "Bel", "Calp", "Cor", "Dom", "Fulv", "Grat", "Hort", "Lent", "Maec", "Naev",
                       "Ovin", "Pomp", "Sabin", "Terent", "Ulp", "Verg", "Vol", "Acil", "Cael", "Flam", "Gemin",
                       "Herenn", "Muc", "Petron", "Scrib"),
                      ("ius", "anus", "inus", "ilius", "onius", "ellus", "ullus", "enus", "atius", "idius")),),
        "infix": (("", "an", "er", "il", "on", "ur", "ac", "ent"),),
    },
    "breton": {
        "first_male": ((("Al", "Ber", "Cel", "Dor", "Ed", "Fran", "Gil", "Gus", "Hen", "Jac", "Lor", "Mar", "Nor", "Phil",
                         "Rag", "Rob", "Ser", "Thi", "Vin", "Ys", "Aub", "Gis"),
                        ("ain", "ard", "ert", "ien", "ond", "ric", "ault", "as", "on", "el", "bert", "mond")),),
        "first_female": ((("Al", "Ber", "Cel", "Dor", "El", "Fran", "Gis", "Hel", "Jac", "Lor", "Mar", "Nor", "Ros", "Ser",
                           "Viv", "Ys", "Aud", "Clo"),
                          ("ette", "elle", "ine", "ise", "ane", "ie", "enne", "otte", "iane", "ore")),),
        "surname": ((("Bel", "Cor", "Dau", "Fon", "Gar", "Lam", "Mar", "Mon", "Ren", "Sar", "Val", "Ver", "Bran", "Chau",
                      "Dur", "Gir", "Jor", "Lav", "Mor", "Pel", "Roch", "Sauv", "Tur", "Vill", "Beau", "Clar"),
                     ("ard", "elle", "ine", "ois", "ault", "ier", "ette", "ond", "ac", "eaux", "aine", "ant")),),
        "infix": (("", "en", "ar", "ol", "ev", "or"),),
    },
    "nord": {
        "first_male": ((("Ag", "Arn", "Bjar", "Brand", "Dag", "Ein", "Frod", "Geir", "Grim", "Hal", "Hrod", "Ing", "Kjel",
                         "Orm", "Rol", "Skar", "Sven", "Thor", "Ulf", "Vig", "Eg", "Hun", "Ott", "Stein"),
                        ("i", "ar", "ulf", "mund", "gar", "ir", "olf", "rik", "vald", "bjorn", "ald", "grim")),),
        "first_female": ((("Ast", "Ber", "Dag", "Ey", "Frey", "Gud", "Hild", "Ing", "Jor", "Ran", "Sig", "Sol", "Thor",
                           "Ulf", "Val", "Ald", "Bryn", "Hel"),
                          ("a", "dis", "run", "hild", "rid", "veig", "ny", "borg", "laug", "gerd")),),
        "surname": ((("Frost", "Iron", "Storm", "Wolf", "Bear", "Snow", "Stone", "Raven", "Elk", "Oak", "Ash", "Thunder",
                      "Grey", "Black", "Red", "White", "Horn", "Fire", "Winter", "Mead", "Battle", "Rune", "Sky", "Hawk",
                      "Ice"),
                     ("-Hand", "-Mane", "-Heart", "-Blade", "-Shield", "-Brow", "-Fist", "-Song", "-Beard", "-Born",
                      "-Hammer", "-Axe", "-Eye", "-Tooth", "-Mantle", "-Helm", "-Arm", "-Strider")),),
    },
    "redguard": {
        "first_male": ((("Ab", "Al", "Ash", "Bar", "Faz", "Ham", "Has", "Jab", "Kas", "Mah", "Naz", "Qas", "Rah", "Sal",
                         "Tah", "Yus", "Zaf", "Kam", "Dar", "Har"),
                        ("ir", "im", "ar", "an", "id", "ul", "az", "eem", "un", "ad", "ush")),),
        "first_female": ((("Ad", "Al", "Bas", "Fa", "Hal", "Ja", "Ka", "La", "Ma", "Na", "Ra", "Sa", "Ta", "Ya", "Za",
                           "Ha"),
                          ("ra", "ima", "ira", "ina", "ah", "iya", "ara", "ila", "ena", "isa")),),
        "surname": ((("al-", "at-", "ben-"),
                     ("Ha", "Ma", "Qa", "Ra", "Sa", "Ta", "Za", "Fa", "Ka", "Na", "Ja", "Ba"),
                     ("zir", "kar", "dim", "shan", "hir", "bar", "fir", "ris", "dar", "sir", "lal", "run", "ziq", "bir",
                      "mal", "tan")),),
    },
    "dark elf": {
        "first_male": ((_DUN_ROOTS, ("vel", "ren", "ryn", "vas", "dyn", "las", "nor", "vyn", "rus", "dil", "vos", "en",
                                     "an", "os")),),
        "first_female": ((_DUN_ROOTS, ("sa", "ena", "ys", "yne", "dra", "ri", "ala", "nia", "va", "ea", "eth")),),
        "surname": ((("Dre", "Sad", "Ar", "Ver", "Hlo", "Gil", "Ul", "Rav", "Tel", "Dra", "Ind", "Ser", "Lle", "Mor",
                      "Ner", "Oth", "Sal", "Uve", "Ald", "Fal", "Hle", "Mav", "Rel", "Vel"),
                     ("ys", "ri", "ethi", "aran", "orvin", "ano", "ilu", "eth", "eni", "obar", "ari", "elas", "ovys",
                      "ethran")),),
        "infix": (("", "al", "en", "or", "ul", "ar"),),
    },
    "high elf": {
        "first_male": ((_ALT_ROOTS, ("anar", "ano", "elmo", "yarel", "wen", "lian", "ion", "drenn", "elion", "emar",
                                     "omir", "indil", "derion", "dil", "galmo", "oril")),),
        "first_female": ((_ALT_ROOTS, ("anwe", "iel", "anya", "alda", "ielle", "inde", "iraen", "ae", "ia", "enwe")),),
        "surname": ((("Aren", "Cal", "Ery", "Fin", "Ilm", "Lor", "Nar", "Quel", "Sil", "Tal", "Ula", "Var", "Aer", "Ond",
                      "Sor", "Tir"),
                     ("dil", "ion", "ire", "mar", "wen", "thil", "dor", "anir", "ethel", "oril", "andis", "umbre")),),
        "infix": (("", "an", "el", "ar", "in"),),
    },
    "wood elf": {
        "first_male": ((_BOS_ROOTS, ("ngvir", "enlin", "ngor", "nel", "rindir", "endal", "rthir", "rolian", "ron",
                                     "elen", "ronk", "lorn", "ruin", "gnar", "rin", "dor")),),
        "first_female": ((_BOS_ROOTS, ("wen", "ia", "eth", "ril", "enne", "lia", "nor", "sa")),),
        "surname": ((("Arrow", "Bark", "Bough", "Branch", "Fern", "Green", "Moss", "Oak", "Pine", "Root", "Thorn", "Vale",
                      "Wild", "Wood", "Yew", "Leaf", "Glade", "Brook", "Briar", "Willow", "Hollow", "Ivy"),
                     ("-Swift", "-Walker", "-Strider", "-Runner", "-Eye", "-Leaf", "-Foot", "-Bow", "-Shadow",
                      "-Seeker", "-Shot", "-Hunter", "-Stalker", "-String", "-Song", "-Dancer", "-Tracker")),),
    },
    "orc": {
        "first_male": ((_ORC_FIRST, ("ronak", "rak", "z", "namub", "bash", "nag", "ag", "og", "ub", "th", "lub",
                                     "mash", "rol", "or", "arz", "gol")),),
        "first_female": ((("Ag", "Bor", "Bul", "Dur", "Ghar", "Ghor", "Lash", "Maz", "Mur", "Rol", "Shar", "Shel", "Ug",
                           "Yat", "Gul", "Mog"),
                          ("a", "ash", "ol", "ul", "ra", "za", "ub", "ga", "akh", "ia")),),
        "surname": ((("gro-",), *_ORC_CLAN),),
        "surname_female": ((("gra-",), *_ORC_CLAN),),
    },
    "argonian": {
        "first_male": ((("Ah", "Bee", "Dar", "Dee", "Gul", "Haj", "Jaree", "Ket", "Mee", "Nee", "Ree", "Sei", "Tal",
                         "Tee", "Vee", "Wee", "Zee", "Huk", "Mach", "Okee"),
                        ("-Ja", "-Ei", "-Lan", "-Rah", "-Sa", "-Wan", "-Lei", "-Tah", "-Neeus", "-Jee", "-Ma", "-Kai")),),
        "first_female": ((("Ah", "Bee", "Dee", "Jee", "Kee", "Mee", "Nee", "Ree", "Shah", "Tee", "Wee", "Zee", "Wu",
                           "Ush", "Ma", "Na"),
                          ("-Lan", "-Rah", "-Sa", "-Wan", "-Lei", "-Tah", "-Jee", "-Ma", "-Ka", "-Va", "-Neeja",
                           "-Ree")),),
        "surname": (_ARG_SURNAME,),
    },
    "khajiit": {
        "first_male": ((_KHA_PRE, ("zargo", "skar", "dasha", "hirr", "jhan", "darr", "kirr", "zhar", "ssa", "baan",
                                   "ttan", "virr", "rasha", "jirr", "qara", "shan", "bhar")),),
        "first_female": ((_KHA_PRE, ("zhara", "sana", "dasha", "shira", "nara", "tasha", "jhira", "virra", "zinna",
                                     "rasha", "qara", "hanna")),),
        "surname": (_KHA_TRAITS, _KHA_COMPOUND),
    },
    "dremora": {
        "first_male": ((("Kyn", "Val", "Mar", "Dre", "Kath", "Ran", "Vel", "Xar", "Mal", "Zul", "Bael", "Kraz", "Hak",
                         "Lur"),
                        ("val", "kyn", "gas", "zek", "var", "ehk", "xes", "kor", "or", "zak", "rek", "mor")),),
        "first_female": ((("Kyn", "Val", "Dre", "Kath", "Vel", "Mal", "Xar", "Zul"),
                          ("reeve", "kyna", "gasa", "ura", "ehka", "kora")),),
        "surname": ((("of ",), ("the Churl", "Coldharbour", "the Deadlands", "the Ashpit", "the Burning Wastes",
                                "the Brass Fortress", "the Chasm", "the Spire")),
                    (("Flame-", "Oath-", "Ash-", "Scourge-", "Blood-", "Doom-", "Soul-", "Gloom-"),
                     ("Bound", "Sworn", "Blade", "Born", "Brand", "Reaver"))),
    },
}

_RACE_ALIASES = {
    "dunmer": "dark elf",
    "altmer": "high elf",
    "bosmer": "wood elf",
    "orsimer": "orc",
    "golden saint": "high elf",
    "dark seducer": "dark elf",
}


def is_generic_name(name: str) -> bool:
    """Return True if *name* looks like an unnamed generic role rather than a proper character."""
    clean = " ".join(str(name or "").split()).strip()
    if not clean:
        return True
    if clean.lower() in {"oblivion local", "unknown", "npc", "stranger"}:
        return True
    return any(pattern.search(clean) for pattern in GENERIC_PATTERNS)


def split_name(name: str) -> tuple[str, str]:
    """``("Gaius", "Hlervu")`` for "Gaius Hlervu"; ``("Scouts-Many-Marshes", "")`` for a single name."""
    clean = " ".join(str(name or "").split()).strip()
    first, _, rest = clean.partition(" ")
    return first, rest


def family_key(family: str) -> str:
    """Comparable family name: lower case, and an Orc clan is one clan whether written gro- (sons) or gra-."""
    low = " ".join(str(family or "").split()).strip().lower()
    return "gro-" + low[4:] if low.startswith("gra-") else low


def _u32(digest: bytes, offset: int) -> int:
    return int.from_bytes(digest[offset:offset + 4], "little")


def _build(patterns: _P, digest: bytes, infix: tuple[str, ...] = ()) -> str:
    pattern = patterns[_u32(digest, 0) % len(patterns)]
    parts = [choices[_u32(digest, 4 + 4 * i) % len(choices)] for i, choices in enumerate(pattern)]
    if infix and len(parts) == 2:
        parts.insert(1, infix[_u32(digest, 24) % len(infix)])
    out = ""
    for part in parts:
        # "Ind" + "dra" reads "Indra", not "Inddra".
        out += part[1:] if out and part and out[-1].lower() == part[0].lower() and part[0].isalpha() else part
    return out


def _norm_race(race: str, gender: str) -> tuple[str, str]:
    race_key = _RACE_ALIASES.get(str(race).strip().lower(), str(race).strip().lower())
    if race_key not in _RACE_NAMES:
        race_key = "imperial"
    sex_key = "female" if str(gender).strip().lower().startswith("f") else "male"
    return race_key, sex_key


class NameBook:
    """Hands out every full name, first name and family name to one NPC only, and keeps canon names out."""

    def __init__(self, canon_names: Iterable[str] = ()) -> None:
        self._full: dict[str, str] = {}
        self._first: dict[str, str] = {}
        self._family: dict[str, str] = {}
        self._canon_full: set[str] = set()
        self._canon_family: set[str] = set()
        self._canon_single: set[str] = set()
        for raw in canon_names:
            name = " ".join(str(raw or "").split()).strip()
            if not name or is_generic_name(name):
                continue
            low = name.lower()
            self._canon_full.add(low)
            first, family = split_name(low)
            if family:
                self._canon_family.add(family_key(family))
            else:
                self._canon_single.add(first)

    def _free(self, ref: str, name: str, *, strict_first: bool = True) -> bool:
        low = " ".join(name.split()).strip().lower()
        first, family = split_name(low)
        family = family_key(family)
        if not low or low in self._canon_full or first in self._canon_single or (family and family in self._canon_family):
            return False
        checks = [(self._full, low), (self._family, family)] + ([(self._first, first)] if strict_first else [])
        return all(not key or table.get(key, ref) == ref for table, key in checks)

    def claim(self, ref: str, name: str, *, strict_first: bool = True) -> bool:
        """Give *name* to *ref* if no other NPC holds its full, first or family name; True when *ref* owns it."""
        ref = str(ref or "").strip().upper()
        if not self._free(ref, name, strict_first=strict_first):
            return False
        low = " ".join(name.split()).strip().lower()
        first, family = split_name(low)
        self._full[low] = ref
        self._first.setdefault(first, ref)
        if family:
            self._family[family_key(family)] = ref
        return True

    def owner(self, name: str) -> str:
        return self._full.get(" ".join(str(name).split()).strip().lower(), "")

    def generate(self, ref: str, seed_key: str, *, race: str = "imperial", gender: str = "male") -> str:
        """A deterministic name for *ref* that repeats nothing already handed out, claimed for *ref*."""
        race_key, sex_key = _norm_race(race, gender)
        firsts, lasts = _RACE_NAMES[race_key][sex_key]
        proc = _PROC[race_key]
        proc_first = proc[f"first_{sex_key}"]
        proc_family = proc.get(f"surname_{sex_key}") or proc["surname"]
        infix = proc.get("infix", ((),))[0]
        candidate = ""
        for strict_first in (True, False):
            for attempt in range(2400):
                digest = hashlib.sha256(f"{seed_key}|{race_key}|{sex_key}|{attempt}".encode("utf-8")).digest()
                if attempt < 64:  # hand-picked names first (attempt 0 matches the original generator)
                    first, last = firsts[_u32(digest, 0) % len(firsts)], lasts[_u32(digest, 4) % len(lasts)]
                else:
                    wide = attempt >= 1200
                    first = (firsts[_u32(digest, 8) % len(firsts)] if digest[28] & 1 and not wide
                             else _build(proc_first, digest[:28], infix if wide else ()))
                    last = (lasts[_u32(digest, 12) % len(lasts)] if digest[29] & 1 and not wide
                            else _build(proc_family, hashlib.sha256(digest).digest(), infix if wide else ()))
                candidate = first if ("-" in first and first.count("-") >= 2) else f"{first} {last}"
                if self.claim(ref, candidate, strict_first=strict_first):
                    return candidate
        return candidate  # unreachable in practice: tens of thousands of names per race and sex


def generate_lore_name(
    seed_key: str,
    *,
    race: str = "imperial",
    gender: str = "male",
    used_names: set[str] | None = None,
) -> str:
    """Deterministically generate a race- and gender-appropriate Cyrodiil name not in *used_names*."""
    book = NameBook()
    for i, name in enumerate(sorted(used_names or ())):
        book.claim(f"USED{i}", name)
    return book.generate(seed_key, seed_key, race=race, gender=gender)


def assign_unique_name(ref_id: str, raw_name: str, race: str = "imperial", sex: str = "male", *, used_names: set[str] | None = None) -> str:
    """Return a deterministic lore name for a generic NPC reference (no name book: the first, canon-free pick)."""
    if not is_generic_name(raw_name):
        return raw_name.strip()
    return generate_lore_name(f"{ref_id}|{raw_name}", race=race, gender=sex, used_names=used_names)


class NameRegistry:
    """Stable per-reference name registry for generic Oblivion actors."""

    def __init__(self, reserved: Mapping[str, str] | None = None) -> None:
        self._by_ref: dict[str, str] = {str(k).upper(): str(v) for k, v in (reserved or {}).items() if str(v).strip()}
        self._book = NameBook()
        for ref, name in self._by_ref.items():
            self._book.claim(ref, name)

    def resolve(
        self,
        ref_id: str,
        raw_name: str,
        *,
        race: str = "imperial",
        gender: str = "male",
        world_seed: str = "",
    ) -> tuple[str, bool]:
        """Return ``(display_name, was_generated)``. Named canon NPCs keep their canon name."""
        key = str(ref_id or "").strip().upper()
        if key and key in self._by_ref:
            return self._by_ref[key], True
        if not is_generic_name(raw_name):
            return raw_name.strip(), False
        generated = self._book.generate(key or raw_name, f"{world_seed}|{key}|{raw_name}", race=race, gender=gender)
        if key:
            self._by_ref[key] = generated
        return generated, True

    def set_custom(self, ref_id: str, name: str) -> None:
        key = str(ref_id or "").strip().upper()
        clean = " ".join(str(name or "").split()).strip()
        if key and clean:
            self._by_ref[key] = clean
            self._book.claim(key, clean, strict_first=False)

    def to_dict(self) -> dict[str, str]:
        return dict(self._by_ref)
