/* A tiny UCI program for scripts/check_chess_pack.py. Not a chess engine: it
 * looks the position up in a table of recorded answers, the file that the UCI
 * option Table names ("<position command>\t<move>" per line). Compiled with
 * -DTABLE='"<file>"' it needs no option. */
#include <stdio.h>
#include <string.h>

#ifdef NEEDS_LIBRARY
int from_a_library(void);
#endif

static char line[16384], row[16384], position[16384];
#ifndef TABLE
#define TABLE ""
#endif
static char table[4096] = TABLE;

static const char *find(void) {
    static char move[16];
    size_t length = strlen(position);
    FILE *file = fopen(table, "r");
    strcpy(move, "(none)");
    while (file && fgets(row, sizeof row, file))
        if (!strncmp(row, position, length) && row[length] == '\t')
            sscanf(row + length + 1, "%15s", move);
    if (file) fclose(file);
    return move;
}

int main(void) {
#ifdef NEEDS_LIBRARY
    from_a_library();
#endif
    setvbuf(stdout, NULL, _IOLBF, 0);
    while (fgets(line, sizeof line, stdin)) {
        line[strcspn(line, "\r\n")] = 0;
        if (!strcmp(line, "uci")) puts("id name table\noption name Table type string\nuciok");
        else if (!strcmp(line, "isready")) puts("readyok");
        else if (!strncmp(line, "setoption name Table value ", 27))
            snprintf(table, sizeof table, "%s", line + 27);
        else if (!strncmp(line, "position ", 9)) strcpy(position, line);
        else if (!strncmp(line, "go", 2)) printf("bestmove %s\n", find());
        else if (!strcmp(line, "quit")) break;
    }
    return 0;
}
