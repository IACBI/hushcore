// The few WDK names that Common.h and Ring.cpp use, so that ring_test.cpp can run the ring in
// user mode on any platform. Not part of the driver build.
#pragma once

#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#ifndef _WIN32
#define __cdecl
#endif

#define _In_
#define _In_opt_
#define _Out_
#define _In_reads_bytes_(x)
#define _Out_writes_bytes_(x)
#define _Out_writes_bytes_opt_(x)
#define VOID void
#define TRUE 1
#define FALSE 0
#define STDMETHODIMP_(type) type

typedef unsigned char UCHAR, *PUCHAR, BOOLEAN, KIRQL;
typedef void* PVOID;
typedef int32_t LONG, NTSTATUS;
typedef uint32_t ULONG, *PULONG;
typedef uint64_t ULONG64, ULONGLONG;
typedef size_t SIZE_T;
typedef int KSPIN_LOCK;

constexpr NTSTATUS STATUS_SUCCESS = 0;
constexpr NTSTATUS STATUS_INSUFFICIENT_RESOURCES = -1;
constexpr NTSTATUS STATUS_INVALID_PARAMETER = -2;
constexpr NTSTATUS STATUS_NOINTERFACE = -3;

struct GUID {
    unsigned char bytes[16];
};
typedef const GUID& REFIID;
inline bool IsEqualGUID(REFIID a, REFIID b) { return memcmp(&a, &b, sizeof(GUID)) == 0; }
constexpr GUID IID_IUnknown = {};

struct IUnknown {
    virtual NTSTATUS QueryInterface(REFIID, PVOID*) = 0;
    virtual ULONG AddRef() = 0;
    virtual ULONG Release() = 0;
};

struct PCFILTER_DESCRIPTOR;
typedef struct DEVICE_OBJECT* PDEVICE_OBJECT;
typedef struct IRP* PIRP;
typedef struct IResourceList* PRESOURCELIST;
typedef struct KSDATARANGE* PKSDATARANGE;
typedef struct KSDATAFORMAT* PKSDATAFORMAT;

#define POOL_FLAG_NON_PAGED 0
inline PVOID ExAllocatePool2(ULONG64, SIZE_T size, ULONG) { return calloc(1, size); }
inline void ExFreePoolWithTag(PVOID p, ULONG) { free(p); }
inline void KeInitializeSpinLock(KSPIN_LOCK* lock) { *lock = 0; }
inline void KeAcquireSpinLock(KSPIN_LOCK*, KIRQL* irql) { *irql = 0; }
inline void KeReleaseSpinLock(KSPIN_LOCK*, KIRQL) {}
inline LONG InterlockedIncrement(LONG* value) { return ++*value; }
inline LONG InterlockedDecrement(LONG* value) { return --*value; }
#define RtlCopyMemory memcpy
#define RtlZeroMemory(p, n) memset(p, 0, n)
